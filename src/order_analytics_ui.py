"""Standalone native dashboard. All query/export work stays off the GUI thread."""
from datetime import date, timedelta, datetime
from pathlib import Path
import json
from decimal import Decimal, ROUND_HALF_UP
import analytics_stage_totals as stages
from PySide6.QtCore import Qt, QTimer, QSignalBlocker
from PySide6.QtWidgets import (QWidget,QVBoxLayout,QHBoxLayout,QLineEdit,QComboBox,QTabWidget,
    QProgressBar,QMessageBox,QInputDialog,QTableWidget,QTableWidgetItem,QAbstractItemView,QSpinBox,QScrollArea)
from ui_controls import button,label
from business_ui import grid
from ui_tasks import Worker
import order_analytics as service
import order_analytics_exports as exports
import export_locations
import analytics_lifecycle_scope as lifecycle_scope
from timed_exports import ORDER_REPORTS


def formatted(v):
    if v is None:return '未确认'
    if isinstance(v,(int,float)) or hasattr(v,'as_tuple'):return f'{v:,.2f}'
    return str(v)


def query_for_display(path, spec, progress, cancel):
    report = service.collect_overview(path, spec, progress, cancel)
    progress('统计各阶段已知合计和待核款数')
    return report, stages.display_index(report['rows'], cancel)


def stage_texts(totals, mode):
    result = []
    for value, pending in zip(totals.get(mode), totals.pending(mode)):
        if isinstance(value, str):
            label = value
        elif mode == 'value':
            label = f"{Decimal(value).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):,.2f}"
        else:
            label = format(Decimal(value), ',f')
            if '.' in label:
                label = label.rstrip('0').rstrip('.')
        if label == stages.PENDING:
            label = f'待核（{pending:,} 款）'
        elif pending:
            label += f' · {pending:,} 款待核'
        result.append(label)
    return result


class AnalyticsWidget(QWidget):
    def __init__(self,host):
        super().__init__(host);self.host=host;self.worker=None;self.basis_worker=None;self.stale=False;self.report=None;self.page=0;self.drill=None;self.selected=set();self.close_pending=False
        self.details=None
        self.views_path=Path(host.repository.folder)/'analytics_views.json'
        # A small workspace must scroll instead of forcing the fixed-height
        # funnel, both filter bars and the result table onto the same pixels.
        frame=QVBoxLayout(self)
        frame.setContentsMargins(0,0,0,0)
        self.surface=QScrollArea(self)
        self.surface.setWidgetResizable(True)
        self.surface.setFrameShape(QScrollArea.Shape.NoFrame)
        self.surface.setAccessibleName('经营分析条件、漏斗与报表')
        body=QWidget()
        self.surface.setWidget(body)
        frame.addWidget(self.surface)
        v=QVBoxLayout(body);self.heading=heading=label('经营分析 · 六阶段汇总与漏斗趋势','section');heading.setToolTip('门店回传 → 运营签发 → 聚水潭分配 → 付款 → 收货；原五段比率定义保留。');v.addWidget(heading)
        f=QHBoxLayout();self.start=QLineEdit(date.today().isoformat());self.end=QLineEdit(date.today().isoformat())
        for title,edit in [('业务日期',self.start),('至',self.end)]:f.addWidget(label(title));edit.setMaximumWidth(130);f.addWidget(edit)
        for days,text in ((1,'今天'),(7,'近7天'),(30,'近30天'),(90,'多轮复盘·近90天')):f.addWidget(button(text,lambda checked=False,n=days:self.set_dates(n)))
        self.views=QComboBox();self.views.addItem('常用视图',None);f.addWidget(self.views,1);self.views.activated.connect(self.load_view);v.addLayout(f)
        f=QHBoxLayout();self.search=QLineEdit();self.search.setPlaceholderText('搜索门店名称、订单号、商品名称或编码');self.search.setClearButtonEnabled(True);f.addWidget(self.search,2)
        self.stores=QLineEdit();self.stores.setPlaceholderText('门店编码，逗号分隔；留空全部');f.addWidget(self.stores,1)
        self.warehouse=QComboBox();self.warehouse.addItems(['全部仓','河北仓','山东仓']);f.addWidget(self.warehouse)
        self.group=QComboBox();self.group.addItems(['全部属性',*service.GROUPS]);f.addWidget(self.group)
        self.rounds=QSpinBox();self.rounds.setRange(1,30);self.rounds.setValue(8);self.rounds.setSuffix('轮复盘');f.addWidget(self.rounds);self.rounds.valueChanged.connect(self.dirty)
        self.query_btn=button('查询',self.query,True);f.addWidget(self.query_btn);v.addLayout(f)
        self.more=QWidget();extra=QHBoxLayout(self.more);extra.setContentsMargins(0,0,0,0);extra.addWidget(button('按补货计划选择门店',self.choose_plan));self.category=QLineEdit();self.category.setPlaceholderText('分类组精确名称（选填，如快销）；留空全部');extra.addWidget(self.category,1);self.category.textChanged.connect(self.dirty);v.addWidget(self.more);self.more.hide()
        toggle=button('更多筛选',lambda:self.more.setVisible(not self.more.isVisible()));f.insertWidget(f.count()-1,toggle)
        self.applied=label('先查询；无需计算本次补货，也无需启用 AI。','muted');v.addWidget(self.applied)
        from stock_diagnosis_ui import open_diagnosis
        extra.addWidget(button('诊断本次工作台',lambda:open_diagnosis(self.host)))
        self.as_of=QLineEdit();self.as_of.setPlaceholderText('历史截至（选填，如2026-11-12T12:00:00+08:00）');extra.addWidget(self.as_of,1);self.as_of.textChanged.connect(self.dirty)
        for edit in (self.start,self.end,self.search,self.stores):edit.textChanged.connect(self.dirty);edit.returnPressed.connect(self.query)
        self.warehouse.currentIndexChanged.connect(self.dirty);self.group.currentIndexChanged.connect(self.dirty)
        self.metric_row=metric_row=QHBoxLayout();metric_row.addWidget(label('生命周期范围'))
        self.lifecycle_range=QComboBox()
        for key,title in lifecycle_scope.OPTIONS:self.lifecycle_range.addItem(title,key)
        self.lifecycle_range.setToolTip('按当前仓单进度筛选；待付款及以后包含尚未确认付款的订单。无要货而提前结束的订单不算到达付款。')
        self.lifecycle_range.currentIndexChanged.connect(self.dirty);metric_row.addWidget(self.lifecycle_range)
        metric_row.addWidget(label('漏斗指标'))
        self.metric_choice=QComboBox()
        for title,key in [('商品货值','value'),('商品款数','skus'),('商品数量','quantity'),('预计可售天数','coverage')]:self.metric_choice.addItem(title,key)
        metric_row.addWidget(self.metric_choice);self.metric_choice.currentIndexChanged.connect(self.change_metric)
        metric_row.addWidget(label('天数共同对比至'))
        self.coverage_through=QComboBox()
        for stage in service.STAGES:self.coverage_through.addItem(service.NAMES[stage],stage)
        self.coverage_through.setCurrentIndex(1);self.coverage_through.currentIndexChanged.connect(self.dirty);metric_row.addWidget(self.coverage_through)
        metric_row.addWidget(label('选择后查询；固定当时预测，实收新增天数不是当前库存。','muted'),1);v.addLayout(metric_row)
        self.coverage_note=label('','muted');self.coverage_note.setWordWrap(True);v.addWidget(self.coverage_note)
        self.bar=QProgressBar();self.bar.setRange(0,100);self.bar.setValue(0);self.bar.setMaximumHeight(16);v.addWidget(self.bar);self.bar.hide()
        self.note=label('未查询','muted');v.addWidget(self.note)
        self.funnel=QTableWidget(3,6);self.funnel.setHorizontalHeaderLabels(['必采属性',*[service.NAMES[s] for s in service.STAGES]])
        self.funnel.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers);self.funnel.setFixedHeight(136)
        self.funnel.verticalHeader().hide();self.funnel.horizontalHeader().setStretchLastSection(True)
        for i in range(6):self.funnel.setColumnWidth(i,185)
        v.addWidget(self.funnel)
        self.crumb=label('全部查询结果','section');v.addWidget(self.crumb)
        self.tabs=QTabWidget();self.tables={};self.models={}
        for key,title in [('store','门店汇总'),('warehouse','门店分仓'),('order','订单漏斗'),('detail','商品明细'),('pending','准入待核'),('history','多轮复盘'),('rounds','门店逐轮天数')]:
            table,model=grid(self,[]);self.tables[key]=table;self.models[key]=model;self.tabs.addTab(table,title)
            table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
            if key in ('store','warehouse','order'):table.doubleClicked.connect(lambda idx,k=key:self.open_detail(k,idx.row()))
        self.tables['detail'].doubleClicked.connect(self.coverage_explanation)
        self.tables['order'].selectionModel().selectionChanged.connect(self.select_orders)
        from workflow_dashboard_ui import Dashboard
        self.workflow=Dashboard(self);self.tabs.addTab(self.workflow,'全流程与漏斗率趋势')
        from joined_analytics_ui import Criteria
        self.criteria=Criteria(self,v)
        self.tabs.setMinimumHeight(215)
        self.tabs.currentChanged.connect(self.change_tab);v.addWidget(self.tabs,1)
        self.navigation_row=row=QHBoxLayout();row.addWidget(button('← 返回全部',self.back));row.addWidget(button('◀ 上一页',lambda:self.turn(-1)));row.addWidget(button('下一页 ▶',lambda:self.turn(1)));self.page_note=label('');row.addWidget(self.page_note,1)
        row.addWidget(button('清空订单勾选',self.clear_selected));v.addLayout(row)
        self.export_row=row=QHBoxLayout();self.export_kind=QComboBox()
        for kind, title in ORDER_REPORTS.items():self.export_kind.addItem(title,kind)
        row.addWidget(self.export_kind);self.export_btn=button('导出当前范围',lambda:self.export(False),True);row.addWidget(self.export_btn)
        self.schedule_btn = button('设为定时导出', self.schedule_report)
        self.schedule_btn.setToolTip('将所选报表和已查询范围带到定时工作台')
        row.addWidget(self.schedule_btn)
        self.selected_btn=button('导出所选订单',lambda:self.export(True));row.addWidget(self.selected_btn)
        row.addWidget(button('保存常用视图',self.save_view));row.addWidget(button('复制 AI 分析指令',self.copy_prompt));self.cancel_btn=button('■ 停止当前任务',self.cancel);row.addWidget(self.cancel_btn);v.addLayout(row)
        self.timer=QTimer(self);self.timer.setInterval(1000);self.timer.timeout.connect(self.heartbeat);self.ticks=0
        self.update_timer=QTimer(self);self.update_timer.setInterval(30000);self.update_timer.timeout.connect(self.check_update);self.update_timer.start()
        self.load_views();self.controls()

    def check_update(self):
        if not self.isVisible() or not self.report or self.worker or self.basis_worker or self.close_pending:return
        report=self.report;w=Worker(service.validate_basis,(self.host.work_repository.path,report),self);self.basis_worker=w
        def failed(message):
            if self.report is report and not self.close_pending:
                if hasattr(self.host, 'home_console'):
                    self.host.home_console.save_monitor('fulfilment', None)
                self.stale=True;self.note.setText('数据有更新或核验未完成，请重新查询后导出。'+message);self.controls()
        w.failed.connect(failed)
        def finish():
            self.basis_worker=None;w.deleteLater()
            if self.close_pending:QTimer.singleShot(0,self.host.close)
        w.finished.connect(finish);w.start()

    def spec(self):
        return service.query_spec({'from':self.start.text().strip(),'to':self.end.text().strip(),
            'stores':[s.strip() for s in self.stores.text().replace('，',',').split(',') if s.strip()],
            'warehouse':self.warehouse.currentText() if self.warehouse.currentIndex() else '',
            'group':self.group.currentText() if self.group.currentIndex() else '', 'search':self.search.text().strip(),'category':self.category.text().strip(),'rounds':self.rounds.value(),'coverage_through':self.coverage_through.currentData(),'lifecycle_from':self.lifecycle_range.currentData(),
            **self.criteria.spec(),**({'as_of':self.as_of.text().strip()} if self.as_of.text().strip() else {})})

    def choose_plan(self):
        try:
            from replenishment_plans import Repository
            plans=Repository(self.host.work_repository.path).list()
            if not plans:QMessageBox.information(self,'暂无计划','可直接填写门店编码，或到参数设置维护补货计划。');return
            names=[p['name']+' · '+p['id'][:8] for p in plans];chosen,ok=QInputDialog.getItem(self,'选择查询门店','仅复制计划门店范围，不应用参数或修改历史',names,0,False)
            if ok:self.stores.setText(','.join(s['code'] for s in plans[names.index(chosen)]['stores']))
        except Exception as exc:QMessageBox.warning(self,'无法选择',str(exc))

    def set_dates(self,days):
        self.end.setText(date.today().isoformat());self.start.setText((date.today()-timedelta(days=days-1)).isoformat())

    def dirty(self,*_):
        self.applied.setText('筛选条件尚未查询；当前表格与导出仍为上次成功查询的范围。' if self.report else '条件已设置，点击查询。')

    def controls(self):
        busy=self.worker is not None
        if hasattr(self,'workflow'):self.workflow.setEnabled(not busy)
        if hasattr(self,'criteria'):self.criteria.controls(busy)
        self.query_btn.setEnabled(not busy);self.export_btn.setEnabled(not busy and self.report is not None and not self.stale)
        self.schedule_btn.setEnabled(self.export_btn.isEnabled())
        failed_filter=hasattr(self,'criteria') and any(bar and bar.session.error for bar in (self.joined,self.criteria.summary))
        if failed_filter:
            self.export_btn.setEnabled(False)
            self.schedule_btn.setEnabled(False)
        active=self.active_selected()
        self.selected_btn.setEnabled(not busy and bool(active) and not self.stale and not failed_filter);self.cancel_btn.setEnabled(busy)
        self.selected_btn.setText(f'导出所选订单（{len(active)}）' if self.selected else '导出所选订单')
        if self.key()=='workflow':self.cancel_btn.setVisible(busy)

    def start_task(self,fn,args,done,*,route=None,scope=''):
        if self.worker or self.host.closing:return
        center=getattr(self.host,'production_tasks',None)
        export=fn is exports.export
        w=Worker(fn,args,self);self.worker=w;self.ticks=0;self.task_succeeded=False;self.bar.setRange(0,0);self.bar.show();self.controls();self.timer.start()
        w.status.connect(self.note.setText);w.row_progress.connect(self.progress)
        def received(value):
            if self.worker is w and not self.close_pending and (not w.cancel.is_set() or isinstance(value,dict) and 'path' in value):self.task_succeeded=True;done(value)
        w.success.connect(received);w.cancelled.connect(lambda:self.note.setText('已停止，保留上次成功结果。'))
        from readable_ui import failure, failure_message
        if fn is query_for_display:w.cancelled.connect(lambda:self.criteria.fail('已停止'))
        def failed(message):
            if fn is query_for_display:self.criteria.fail(message)
            if self.close_pending:return
            if fn in (service.collect_view,exports.export) and '重新查询' in message:
                self.stale=True;self.note.setText(message);self.controls()
            if center:
                self.note.setText('分析未完成 · '+failure_message(message))
                self.note.setToolTip(message)
            else:
                failure(self,'分析未完成',message)
        w.failed.connect(failed)
        def finish():
            if fn is query_for_display and not self.task_succeeded:
                self.criteria.fail('查询未完成，请重新查询')
            self.timer.stop();self.worker=None;w.deleteLater();self.controls();self.bar.setRange(0,100);self.bar.setValue(100 if self.task_succeeded else 0);self.bar.hide();self.cancel_btn.setText('■ 停止当前任务')
            if self.close_pending:QTimer.singleShot(0,self.host.close)
            elif self.task_succeeded:
                self.render_funnel();self.render()
        w.finished.connect(finish)
        if center:
            center.track(w,'导出经营分析报表' if export else '查询经营分析',
                         scope=scope,route=route or (lambda:open_analytics(self.host)),
                         resources=('files',) if export else ())
        else:
            w.start()

    def heartbeat(self):
        self.ticks+=1;self.cancel_btn.setText(f'■ 停止当前任务（{self.ticks}秒）')

    def progress(self,n,total):self.bar.setRange(0,max(total,1) if total else 0);self.bar.setValue(n)

    def cancel(self):
        if self.worker:self.worker.cancel.set();self.note.setText('正在安全停止，当前读取步骤结束后返回…');self.cancel_btn.setEnabled(False)

    def prepare_close(self):
        if self.worker or self.basis_worker:
            self.close_pending=True;self.update_timer.stop();self.cancel()
            if self.basis_worker:self.basis_worker.cancel.set()
            return False
        return True

    def query(self):
        try:spec=self.spec()
        except Exception as exc:
            self.criteria.fail(str(exc))
            QMessageBox.warning(self,'核对筛选',str(exc))
            return
        self.start_task(query_for_display,(self.host.work_repository.path,spec),lambda result:self.show_report(*result))

    def show_report(self,report,stage_index=None):
        self.stage_index = stages.display_index(report['rows']) if stage_index is None else stage_index
        def base(r):return {k:v for k,v in r['query'].items() if k!='joined_filter'}
        same=bool(self.report and base(report)==base(self.report) and report.get('data_stamp')==self.report.get('data_stamp'))
        if not same:self.selected.clear()
        self.report=report;self.drill=None;self.details=None;self.page=0;self.stale=False
        self.criteria.accept(report)
        totals = self.stage_index.get((), {}).get('ALL')
        if hasattr(self.host, 'home_console'):
            snapshot = None
            if totals is not None and report.get('heads'):
                from home_console_data import clock
                q = report['query']
                days = sorted({head['day'] for head in report['heads']})
                dates = days[0] if len(days) == 1 else days[0] + ' 至 ' + days[-1]
                scope = f"{dates} · {len({h['store'] for h in report['heads']})} 店"
                if q.get('warehouse'):
                    scope += ' · ' + q['warehouse']
                if q.get('joined_filter'):
                    scope += ' · 组合筛选范围'
                snapshot = {'at': clock(), 'scope': scope,
                            'values': {mode: stage_texts(totals, mode) for mode in ('skus', 'quantity', 'value')}}
            self.host.home_console.save_monitor('fulfilment', snapshot)
        self.applied.setText(f"已查询 {report['query']['from']} 至 {report['query']['to']} · 生命周期范围：{lifecycle_scope.label(report['query'])} · 数据截至 {report['as_of']} · 按当时资料与清单")
        m=report['metrics'];self.note.setText(f"查询 {len(report['heads'])} 单，纳入 {m['included_orders']} 单。商品明细纳入 {m['included']:,} 条，排除 {m['excluded']:,} 条，准入待核 {m['pending']:,} 条。")
        self.workflow.set_report(None if report.get('_projection')=='overview' else report)
        self.render_funnel();self.render();self.controls()

    def change_metric(self,*_):
        if not hasattr(self,'funnel'):return
        self.render_funnel();self.render()

    def render_funnel(self):
        if not self.report:return
        report=self.report;mode=self.metric_choice.currentData();coverage=report.get('coverage')
        if mode!='coverage':
            self.render_stage_totals(mode)
            return
        self.funnel.setColumnCount(1+len(service.STAGES))
        self.funnel.setHorizontalHeaderLabels(['必采属性',*[service.NAMES[s] for s in service.STAGES]])
        if not coverage:
            self.funnel.clearContents();self.coverage_note.setText('预计可售天数按当前查询范围计算。');return
        groups=[g for g in service.GROUPS if g!='属性待核' or report['groups'][g]['included'] or report['groups'][g]['pending']]
        self.funnel.setRowCount(len(groups));self.funnel.setFixedHeight(44+46*len(groups))
        for i,g in enumerate(groups):
            self.funnel.setItem(i,0,QTableWidgetItem(g))
            for j,stage in enumerate(service.STAGES,1):
                from coverage_exports import summary_note
                m=coverage['groups'][g];value=m['stage_days'][stage]
                text=('未纳入比较' if stage not in service.STAGES[:service.STAGES.index(coverage['through'])+1] else ('待核' if value is None else f'{value:.1f}天')+f"\n{m['orders']}/{m['round_orders']}单")
                tip=summary_note(m,stage)
                cell=QTableWidgetItem(text);cell.setToolTip(tip);self.funnel.setItem(i,j,cell)
            self.funnel.setRowHeight(i,46)
        if mode=='coverage':
            m=coverage['overview']
            self.coverage_note.setText(f"天数依据：{m['basis_day'] or '无'}；共同对比至{service.NAMES[coverage['through']]}；有效{m['eligible_rows']}/{m['round_rows']}条、{m['orders']}/{m['round_orders']}单。按货值加权，跨轮不累计；下表订单显示各自轮次，未完成留空。")

    def render_stage_totals(self, mode):
        key = tuple(self.drill[k] for k in ('store','warehouse','order') if self.drill and k in self.drill)
        totals = self.stage_index[key]
        groups = ['ALL','必采','非必采'] + (['属性待核'] if '属性待核' in totals else [])
        unit = {'quantity':'库存单位','value':'元','skus':'有量款数'}[mode]
        table = self.funnel
        table.setColumnCount(len(stages.STAGES)+1)
        table.setHorizontalHeaderLabels(['范围 / '+unit, *[s[:-1] for s in stages.STAGE_LABELS]])
        table.setRowCount(len(groups))
        table.setWordWrap(False)
        for i, group in enumerate(groups):
            subtotal = totals.get(group, stages.StageTotals())
            texts = ['合计' if group=='ALL' else group, *stage_texts(subtotal, mode)]
            for j, text in enumerate(texts):
                cell = QTableWidgetItem(text)
                if not i:
                    font = cell.font();font.setBold(True);cell.setFont(font)
                cell.setToolTip(text)
                table.setItem(i,j,cell)
            table.setRowHeight(i,max(31,table.fontMetrics().height()+10))
        table.horizontalHeader().setStretchLastSection(False)
        table.resizeColumnsToContents()
        for j in range(table.columnCount()):
            table.setColumnWidth(j,max(110,table.columnWidth(j)+10))
        table.horizontalHeader().setStretchLastSection(True)
        height = table.horizontalHeader().height()+table.verticalHeader().length()+2*table.frameWidth()
        table.setMinimumHeight(min(height,145))
        table.setMaximumHeight(height+table.horizontalScrollBar().sizeHint().height())
        self.coverage_note.setText('各阶段只加已知值。缺值或准入未明按仓单计待核款数，同款跨单分别计。缺价只影响货值。排除项不计，已知为零显示 0。')

    def coverage_explanation(self,index):
        if self.metric_choice.currentData()!='coverage' or not self.report:return
        from coverage_metrics import item
        from coverage_exports import explanation
        rows=[r for r in self.visible_rows() if r['scope']=='纳入'];pos=self.page*100+index.row()
        if pos>=len(rows):return
        r=rows[pos];d=item(r)
        text=f"{r['name']}（{r['sku']}）\n依据业务日：{r['day']}\n预测日均：{formatted(d['forecast_daily'])} {r['unit']}/天\n可用：{formatted(d['available'])}；在途：{formatted(d['inbound'])}\n"
        for title,key in [('现货可售','available_days'),('含在途覆盖','position_days'),('签发后预计覆盖','signed_position_days'),('当时保护期','protection_days')]:text+=title+'：'+('待核' if d[key] is None else f'{d[key]:.1f}天')+'\n'
        text+='\n各段新增天数＝本环节数量÷当时预测日均\n'
        for stage in service.STAGES:text+=service.NAMES[stage]+'：'+('未取得或待核' if d['stage_days'][stage] is None else f"{d['stage_days'][stage]:.1f}天")+'\n'
        QMessageBox.information(self,'预计可售天数依据',text+'\n'+explanation(d))

    def key(self):return ('store','warehouse','order','detail','pending','history','rounds','workflow')[self.tabs.currentIndex()]

    def visible_rows(self):
        rows=self.report['rows'] if self.report else []
        if self.drill:rows=[r for r in rows if all(r[k]==v for k,v in self.drill.items())]
        return rows

    def _view_ready(self,key):
        if self.report is None or self.report.get('_projection')!='overview':return True
        report=self.report;path=self.host.work_repository.path
        if key=='workflow':
            if self.workflow.report is not None:return True
            if not self.worker and not self.stale:
                self.workflow.note.setText('正在读取当前范围的趋势明细…')
                self.start_task(service.collect_view,(path,report,'workflow'),self.workflow.set_report)
            return False
        metric='coverage' if self.metric_choice.currentData()=='coverage' or key=='rounds' else None
        derived=next((name for name in (metric,'history' if key=='history' else None) if name and name not in report),None)
        if derived:
            if not self.worker and not self.stale:
                self.start_task(service.calculate_view,(report,derived),lambda result:report.__setitem__(derived,result))
            return False
        if key not in ('detail','pending'):return True
        orders=tuple(dict.fromkeys(r['order'] for r in self.visible_rows())) if self.drill else None
        if self.details is not None and self.details[0]==orders:return True
        if orders==():self.details=(orders,[]);return True
        if not self.worker and not self.stale:
            self.start_task(service.collect_view,(path,report,'detail',orders),lambda result:setattr(self,'details',(orders,result['rows'])))
        return False

    def render(self):
        from analytics_identifiers import HEADERS as ID_HEADERS,cells
        key=self.key();self.display_items=[]
        self.criteria.headers()
        flow=key=='workflow'
        self.heading.setVisible(not flow)
        for layout in (self.metric_row,self.navigation_row):
            for i in range(layout.count()):
                if layout.itemAt(i).widget():layout.itemAt(i).widget().setVisible(not flow)
        for i in range(self.export_row.count()):
            widget=self.export_row.itemAt(i).widget()
            if widget:widget.setVisible(not flow or widget is self.cancel_btn and self.worker is not None)
        self.funnel.setVisible(not flow);self.coverage_note.setVisible(not flow);self.crumb.setVisible(not flow and bool(self.drill))
        if not self._view_ready(key):
            if not flow:
                blocker=QSignalBlocker(self.tables[key].selectionModel());self.models[key].replace([]);del blocker
                self.page_note.setText('请重新查询后展开。' if self.stale else '按当前查询范围准备资料…')
            self.controls();return
        if key=='workflow':
            self.workflow.render();self.page_note.setText('趋势页使用自己的周期、维度及筛选；导出本视角保留这些条件。');self.controls();return
        rows=self.details[1] if key in ('detail','pending') and self.details is not None and self.report.get('_projection')=='overview' else self.visible_rows()
        self.crumb.setText('全部查询结果' if not self.drill else ' → '.join(str(v) for v in self.drill.values()))
        if key in ('store','warehouse','order'):
            items=self.report[{'store':'stores','warehouse':'warehouses','order':'orders'}[key]] if self.report else []
            if self.drill:items=[i for i in items if all(i[k]==value for k,value in self.drill.items() if k in i)]
            self.display_items=items
            mode = self.metric_choice.currentData()
            headers, values = [], []
            if mode != 'coverage':
                suffix = {'quantity':'量','value':'货值','skus':'款数'}[mode]
                headers = ['门店','供货仓','补货单号',*[s[:-1]+suffix for s in stages.STAGE_LABELS],
                           '必采签发'+suffix,'非必采签发'+suffix,'准入待核款数']
                empty = stages.StageTotals()
                for item in items:
                    totals = self.stage_index[item['key']]
                    values.append([item['name'],item['warehouse'],item['order'],
                                   *stage_texts(totals['ALL'],mode),
                                   *[stage_texts(totals.get(g,empty),mode)[1] for g in ('必采','非必采')],
                                   item['metrics']['pending']])
        elif key=='rounds':
            from coverage_metrics import STAGES
            headers=['门店','业务日期','供货仓','建议新增天数','签发新增天数','确认新增天数','下单新增天数','实收新增天数','有效商品条数','待核说明']
            items=self.report['coverage']['rounds'] if self.report else []
            if self.drill:items=[i for i in items if all(i.get(k)==v for k,v in self.drill.items() if k!='order')]
            values=[[i['name'],i['day'],i['warehouse'],*[i['coverage']['stage_days'][s] for s in STAGES],i['coverage']['eligible_rows'],'；'.join(i['coverage']['excluded_reasons'])] for i in items]
        elif key=='history':
            from history_diagnostics import HEADERS,table
            headers=HEADERS;review=self.report['history'] if self.report else {'items':[]}
            items=review['items']
            if self.drill:items=[i for i in items if all(i.get(k)==value for k,value in self.drill.items() if k!='order')]
            values=table({'items':items})
        else:
            scoped=[r for r in rows if r['scope']==('待核' if key=='pending' else '纳入')]
            headers=exports.DETAIL_HEADERS;values=scoped
        coverage_mode=self.metric_choice.currentData()=='coverage'
        if coverage_mode and key in ('store','warehouse','order'):
            kind={'store':'stores','warehouse':'warehouses','order':'orders'}[key]
            fields=('store',) if key=='store' else ('store','warehouse') if key=='warehouse' else ('store','warehouse','order')
            lookup={tuple(i[f] for f in fields):i['coverage'] for i in self.report['coverage'][kind]} if self.report else {}
            headers=['门店','供货仓','补货单号','天数依据业务日',*['建议新增天数','签发新增天数','确认新增天数','下单新增天数','实收新增天数'],'有效商品条数','待核说明']
            values=[]
            for i in items:
                m=lookup[tuple(i[f] for f in fields)]
                values.append([i['name'],i['warehouse'],i['order'],m['basis_day'],*[None if m['stage_days'][s] is None else f"{m['stage_days'][s]:.1f}" for s in service.STAGES],m['eligible_rows'],'；'.join(dict.fromkeys(list(m['excluded_reasons'])+[v for s in service.STAGES for v in m['stage_reasons'][s]]))])
        if coverage_mode and key in ('detail','pending'):
            from coverage_exports import DETAIL_HEADERS
            headers=DETAIL_HEADERS
        if key in ('store','warehouse','order'):
            headers=headers[:2]+ID_HEADERS+headers[3:]
            values=[value[:2]+cells(i.get('order_links',[]))+value[3:] for value,i in zip(values,items)]
        self.page=min(self.page,max(0,(len(values)-1)//100));model=self.models[key];model.headers=headers
        blocker=QSignalBlocker(self.tables[key].selectionModel())
        page=values[self.page*100:(self.page+1)*100]
        if key in ('detail','pending') and coverage_mode:
            from coverage_exports import detail_rows
            display=list(detail_rows(page))
        else:display=list(exports.detail_rows(page)) if key in ('detail','pending') else page
        if (coverage_mode and key!='history') or key=='rounds':
            display=[['待核' if value is None else value for value in row] for row in display]
        model.replace(display)
        if key=='order' and self.selected:
            from PySide6.QtCore import QItemSelectionModel
            flags=QItemSelectionModel.SelectionFlag
            for i,item in enumerate(self.display_items[self.page*100:self.page*100+100]):
                if item['order'] in self.selected:
                    self.tables[key].selectionModel().select(model.index(i,0),flags.Rows|flags.Select)
        del blocker
        if coverage_mode and key in ('store','warehouse','order'):
            for column,width in enumerate([240,110,360,260,260,160,160,160,160,160,160,140,300]):self.tables[key].setColumnWidth(column,width)
        elif coverage_mode and key in ('detail','pending'):
            for column in range(len(headers)):self.tables[key].setColumnWidth(column,260 if column in (2,4,6,22) else 180)
        if key=='rounds':
            for column,width in enumerate([180,150,120,160,160,160,160,160,140,360]):self.tables[key].setColumnWidth(column,width)
        if key in ('store','warehouse','order'):
            if not coverage_mode:
                table = self.tables[key]
                table.reading_controller.apply()
                for col in range(len(headers)):
                    table.resizeColumnToContents(col)
                    table.setColumnWidth(col, min(360,max(86,table.columnWidth(col)+12)))
            else:
                for column,width in enumerate((240,110,360,260,260)):self.tables[key].setColumnWidth(column,width)
        self.page_note.setText(f'{len(values)}条 · 第{self.page+1}/{max(1,(len(values)+99)//100)}页 · 已选{len(self.selected)}单，筛选外{len(self.selected-self.active_selected())}单；双击下钻')
        self.controls()

    def change_tab(self,*_):self.page=0;self.render()
    def turn(self,step):self.page=max(0,self.page+step);self.render()
    def back(self):
        # Navigation must not turn a row position into a different store after
        # a refresh. The order selection and applied criteria are independent.
        origin = (self.drill or {}).get('store')
        self.drill = None
        self.render_funnel()
        self.tabs.setCurrentIndex(0)
        stores = (self.report or {}).get('stores', ())
        index = next((i for i, item in enumerate(stores) if origin and item['store']==origin), None)
        self.page = index//100 if index is not None else 0
        self.render()
        if not origin:
            return
        table = self.tables['store']
        if index is None:
            table.selectionModel().clear()
            self.page_note.setText(self.page_note.text()+' · 原门店已不在当前范围，未自动选择其他门店')
        elif (index < len(self.display_items) and self.display_items[index]['store']==origin):
            target = table.model().index(index%100, 0)
            table.setCurrentIndex(target)
            table.scrollTo(target)
            point = table.viewport().mapTo(self.surface.widget(), table.visualRect(target).center())
            self.surface.ensureVisible(point.x(),point.y(),90,min(215,max(0,self.surface.viewport().height()//2-15)))

    def open_detail(self,key,index):
        if not self.report:return
        position=self.page*100+index
        if not 0<=position<len(self.display_items):return
        item=self.display_items[position]
        self.drill={'store':item['store']}
        if key in ('warehouse','order'):self.drill['warehouse']=item['warehouse']
        if key=='order':self.drill['order']=item['order']
        self.render_funnel()
        self.tabs.setCurrentIndex({'store':1,'warehouse':2,'order':3}[key]);self.page=0;self.render()

    def select_orders(self,selected,deselected):
        if self.key()!='order':return
        for selection,add in ((selected,True),(deselected,False)):
            for index in {i.row() for i in selection.indexes()}:
                position=self.page*100+index
                if not 0<=position<len(self.display_items):continue
                number=self.display_items[position]['order']
                self.selected.add(number) if add else self.selected.discard(number)
        self.controls();self.page_note.setText(f'已选 {len(self.selected)} 单；支持跨页选择')

    def active_selected(self):
        if not self.selected or not self.report:return set()
        return self.selected.intersection(r['order'] for r in self.visible_rows()) if self.drill else self.selected.intersection(
            h['number'] for h in self.report['heads'])

    def clear_selected(self):self.selected.clear();self.tables['order'].clearSelection();self.controls()

    def schedule_report(self):
        if not self.report or self.stale:
            QMessageBox.information(self,'先明确范围','请先查询经营分析范围')
            return
        query = dict(self.report['query'])
        wanted = self.active_selected() if self.selected else set(query.get('orders', ()))
        if self.selected and not wanted:
            self.note.setText('已选订单都在筛选外，未建立定时安排。请调整筛选或清空订单勾选。')
            return
        if not wanted and self.drill:
            wanted = {row['order'] for row in self.visible_rows()}
        heads = [h for h in self.report['heads'] if h['number'] in wanted]
        if (wanted or self.drill) and not heads:
            QMessageBox.information(self,'暂无订单','当前范围没有可安排导出的订单。')
            return
        scope = {'query': query}
        if heads:
            scope['orders'] = [h['number'] for h in heads]
            scope['heads'] = [{k: h.get(k) for k in ('number', 'store', 'warehouse', 'revision', 'child_revision', 'digest')}
                              for h in heads]
            query.update(stores=list(dict.fromkeys(h['store'] for h in heads)), as_of=self.report['as_of'])
        self.host.timed_workbench.edit(self.export_kind.currentData(), scope, [query['from'], query['to']])

    def export(self,selected,*,kind=None):
        if not self.report:return
        ordered=[h['number'] for h in self.report['heads']]
        active=self.active_selected()
        orders=[n for n in ordered if n in active] if selected else list(dict.fromkeys(r['order'] for r in self.visible_rows())) if self.drill else None
        if (selected or self.drill) and not orders:QMessageBox.information(self,'暂无订单','当前范围没有可导出的订单。');return
        level=kind or self.export_kind.currentData()
        report=self.workflow.report if level=='workflow' else self.report
        if report is None:return
        name=('全流程与漏斗率趋势' if level=='workflow' else self.export_kind.currentText())+'_'+datetime.now().strftime('%Y%m%d_%H%M%S_%f')+'.xlsx'
        try:
            import export_settings
            configured=export_settings.load(export_locations.config_path(self))
            if configured:target=str(Path(export_settings.validate(configured,True))/name)
            else:target,_=export_locations.save_file(self,'保存经营分析报表',name,'Excel (*.xlsx)')
            if not target:return
            center = getattr(self.host,'production_tasks',None)
            exported = {}

            def view():
                from readable_ui import file_result_dialog
                if not exported:
                    open_analytics(self.host)
                    return
                path,note=exported['path'],exported['note']
                center.show_view(('analytics-export',path),
                                 lambda:file_result_dialog(self.host,[path],'分析报表已导出',note))

            def complete(receipt):
                note = f"纳入{receipt['rows']}条，准入待核{receipt['pending']}条。"
                if receipt.get('retired'):
                    note += f"另有{receipt['retired']}条列入淘汰品剔除明细。"
                if center:
                    exported.update(path=receipt['path'],note=note)
                    self.note.setText('分析报表已导出 · '+note)
                else:
                    from readable_ui import file_results
                    file_results(self,[receipt['path']],'分析报表已导出',note)
            self.start_task(exports.export,(self.host.work_repository.path,report,target,level,orders),complete,
                            route=view if center else None,scope=self.export_kind.currentText())
        except Exception as exc:QMessageBox.warning(self,'未能导出',str(exc))

    def load_views(self):
        self.saved_views=[]
        try:
            if self.views_path.exists():self.saved_views=json.loads(self.views_path.read_text('utf-8'))
            if not isinstance(self.saved_views,list):raise ValueError('视图设置格式错误')
            self.views.clear();self.views.addItem('常用视图',None)
            for view in self.saved_views:self.views.addItem(view['name'],view)
        except Exception as exc:self.note.setText('常用视图读取失败，可继续查询：'+str(exc))

    def copy_prompt(self):
        from PySide6.QtWidgets import QApplication
        gateway=getattr(self.host,'automation',None)
        if not gateway or not gateway.enabled:
            QMessageBox.information(self,'请先启用本机连接','经营分析无需 AI 即可使用；复制 AI 指令前请到“AI 协助”启用本机连接。');return
        if not self.report:QMessageBox.information(self,'先明确范围','请先成功查询需要的业务日期和门店范围。');return
        scope={'instance_id':gateway.instance,'business_date':self.host.job_day,'context_token':gateway.token(),'query':self.report['query']}
        prompt='请使用补货助手 MCP 查询下列范围的五段经营漏斗，分别说明必采、非必采、属性待核的表现，并导出门店经营对比 Excel 到软件已配置目录。\n'+json.dumps(scope,ensure_ascii=False,indent=2)+'\n先核对 workbench_context 的实例、业务日期和 context_token，不一致就停止。用新的 operation_key 调用 query_order_funnel；task_status 确认完成后调用 order_funnel_results，按 next_offset 读完，每页不超过100。区分未导入和0，不把不同可比范围直接相减。读取coverage及definitions说明五段预计可售天数、依据日期、有效范围与缺失原因；固定制单预测，实收新增天数不是当前库存。再用返回的 task_id 和 snapshot_id 调用 export_order_funnel（level=store），等待任务完成后给出文件和实际范围。只读与写本地报表，不计算、不采用、不签发、不修改参数、不采购、不删除。连接不可用不读本机数据库绕过。'
        QApplication.clipboard().setText(prompt);self.note.setText('已复制 AI 分析与导出指令；尚未执行或发送任何任务。')

    def save_view(self):
        try:spec=self.spec()
        except ValueError as exc:QMessageBox.warning(self,'无法保存视图',str(exc));return
        name,ok=QInputDialog.getText(self,'保存常用视图','名称（只保存筛选，不修改业务参数）')
        if not ok or not name.strip():return
        mode,ok=QInputDialog.getItem(self,'日期方式','下次使用时日期如何取值？',['滚动到当天，保留相同天数','固定当前日期范围'],0,False)
        if not ok:return
        view={'name':name.strip(),'query':spec,'rolling_days':(date.fromisoformat(spec['to'])-date.fromisoformat(spec['from'])).days+1 if mode.startswith('滚动') else None}
        from priority_list import atomic_json
        values=[x for x in self.saved_views if x['name']!=view['name']]+[view];atomic_json(self.views_path,values);self.load_views()

    def load_view(self,index):
        view=self.views.itemData(index)
        if not view:return
        try:
            q=service.query_spec(view['query'])
        except (ValueError,TypeError,KeyError) as exc:
            self.note.setText('视图含失效条件，保留当前设置。'+str(exc))
            return
        self.start.setText(q['from']);self.end.setText(q['to'])
        if view.get('rolling_days'):self.set_dates(view['rolling_days'])
        self.stores.setText(','.join(q.get('stores',[])));self.search.setText(q.get('search',''))
        self.warehouse.setCurrentText(q.get('warehouse') or '全部仓');self.group.setCurrentText(q.get('group') or '全部属性')
        self.rounds.setValue(q.get('rounds',8))
        self.category.setText(q.get('category',''))
        self.as_of.setText(q.get('as_of',''))
        self.coverage_through.setCurrentIndex(service.STAGES.index(q.get('coverage_through','signed')))
        self.lifecycle_range.setCurrentIndex(self.lifecycle_range.findData(q.get('lifecycle_from','')))
        try:self.criteria.load(q)
        except ValueError as exc:self.note.setText('常用视图含已失效条件，未发起查询。'+str(exc))


def open_analytics(host):
    host.show_section(3);host.tracking_tabs.setCurrentIndex(1)
