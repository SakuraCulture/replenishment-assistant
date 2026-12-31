"""Plan editor shared by the workbench and the former schedule shortcuts."""
import copy
import statistics
import uuid
from datetime import datetime

from PySide6.QtCore import QDate, QTime, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDateEdit, QDialog, QFormLayout, QHeaderView,
    QHBoxLayout, QLineEdit, QListWidget, QListWidgetItem, QSpinBox, QTableWidgetItem, QTimeEdit,
    QVBoxLayout, QWidget)

from scheduled_replenishment import next_at
from scheduled_ui import fill, table
from stockout_common import WAREHOUSES, today
from timed_task_plan import KINDS, WEEKDAYS, tasks_for, validated
from ui_controls import button, label


PREVIEW_HINT = '按所列顺序认领。前置条件未齐的任务会等待，其他就绪项可先执行。'


def choose(combo, value):
    index = combo.findData(value)
    if index >= 0:
        combo.setCurrentIndex(index)


def scope_text(task, when):
    kind = task['kind']
    if kind == 'restock':
        preset = task['presets'].get(str(when.weekday()), {})
        count = len(preset.get('stores', ()))
        return preset.get('name', '原补货预案')+(f' · {count} 店' if count else '')
    if kind == 'stockout':
        warehouses = '、'.join(task['warehouses'])
        mode = task['mode']
        stores = task.get('stores')
        stores_text = f'{stores} 店' if stores is not None else '已采用门店范围'
        return warehouses if mode == 'warehouse' else stores_text if mode == 'store' else stores_text+' · '+warehouses
    from timed_exports import ORDER_REPORTS, dates
    spec = task['spec']
    start, end = dates(spec, when)
    day = '业务日 '+(end[5:] if start==end else start[5:]+' 至 '+end[5:])
    if spec['type'] not in ORDER_REPORTS:
        return day
    scope = spec.get('scope') or {}
    if scope.get('orders'):
        return f'{day} · 指定 {len(scope["orders"])} 单'
    query = scope.get('query') or {}
    stores = len(query.get('stores') or [])
    return ' · '.join((day, f'{stores} 店' if stores else '全部店', query.get('warehouse') or '全部仓'))


def prerequisites(task):
    kind = task['kind']
    if kind == 'restock':
        options = task.get('template', {})
        from new_product_sources import STATIC
        checks = ['已核验的门店和仓账号']
        if options.get('catalog_source') == 'default':
            checks.append('默认仓资料')
        if STATIC in options.get('new_product_modes', {}).values():
            checks.append('已确认的静态新品清单')
        return '、'.join(checks)
    if kind == 'stockout':
        return '已核验的所选仓账号' if task['mode']=='warehouse' else '门店供货设置、已核验的翱象门店'
    from timed_exports import ORDER_REPORTS
    report_type = task['spec']['type']
    if report_type in ORDER_REPORTS:
        return '所选范围的已签发仓单'
    return {'business_daily':'门店补货建议、两仓库存及日报资料',
            'stockout':'所选业务日的缺货率快照'}[report_type]


def comparable_seconds(manager, task, day):
    kind = task['kind']
    size = None
    samples = []
    if kind == 'restock':
        size = len(task['presets'].get(str(day.weekday()), {}).get('stores', ()))
        runs = manager.host.scheduled.repo.list(limit=25)['items']
        for row in runs:
            count = len(row['stores'])
            if row['state']=='COMPLETE' and (not size or abs(count-size) <= max(2, size*.25)):
                samples.append((row.get('started_at'),row.get('updated')))
    elif kind == 'stockout':
        for row in manager.host.scheduled.dispatch.queue.entries(limit=25):
            req = row['request']
            if row['state']=='COMPLETE' and req['mode']==task['mode'] and set(req.get('warehouses',()))==set(task['warehouses']):
                samples.append((row.get('started_at'),row.get('finished_at')))
    else:
        for row in manager.repo.runs(limit=25):
            if row['state']=='COMPLETE' and row['plan']['type']==task['spec']['type']:
                samples.append((row.get('started_at'),row.get('updated')))
    durations = [(datetime.fromisoformat(stop)-datetime.fromisoformat(start)).total_seconds()
                 for start,stop in samples if start and stop]
    durations = [value for value in durations if value>0]
    return f'约 {max(1, round(statistics.median(durations)/60))} 分钟' if durations else '暂无相近记录'


def preview_rounds(manager, plan):
    if not plan or not plan['start'] or not plan['tasks']:
        return []
    value = plan.get('next_at')
    when = datetime.fromisoformat(value) if value else None
    rounds = []
    estimates = {}
    # Up to three weeks of dates when only one weekday has eligible work.
    for _ in range(3*len(WEEKDAYS)):
        if not when or len(rounds)==3:
            break
        day = when.date()
        rows = []
        for position, (_, task) in enumerate(tasks_for(plan, day), 1):
            scope = scope_text(task,when)
            key = task['id'], scope if task['kind']=='restock' else ''
            if key not in estimates:
                estimates[key] = comparable_seconds(manager,task,day)
            rows.append((f'{position}. {task["name"]}',scope,prerequisites(task),estimates[key],
                         '已开启' if task['retry'] else '关闭'))
        if rows:
            rounds.append((when.strftime('%m-%d %H:%M')+' 开始排队', rows))
        value = next_at(plan,when)
        when = datetime.fromisoformat(value) if value else None
    return rounds


def preview_table():
    view = table(['认领顺序 / 任务','范围 / 业务日','前置条件','预计耗时','补跑'])
    view.setAccessibleName('后续计划分轮预览')
    view.verticalHeader().hide()
    view.setWordWrap(True)
    view.setTextElideMode(Qt.TextElideMode.ElideNone)
    view.setAlternatingRowColors(True)
    view.verticalHeader().setMinimumSectionSize(28)
    view.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    header = view.horizontalHeader()
    header.setStretchLastSection(False)
    header.setSectionResizeMode(2,QHeaderView.ResizeMode.Stretch)
    metrics = view.fontMetrics()
    for column, minimum, sample in ((0,210,'3. 门店缺货率日报（经营版）'),(1,125,'山东仓、河北仓'),
                                    (3,96,'暂无相近记录'),(4,58,'已开启')):
        view.setColumnWidth(column,max(minimum,metrics.horizontalAdvance(sample)+20))
    return view


def fill_preview(view, rounds):
    view.clearSpans()
    view.clearContents()
    view.setRowCount(sum(1+len(tasks) for _,tasks in rounds))
    row = 0
    for title, tasks in rounds:
        heading = QTableWidgetItem(title)
        font = view.font()
        font.setBold(True)
        heading.setFont(font)
        heading.setBackground(QColor('#eaf1f2'))
        view.setItem(row,0,heading)
        view.setSpan(row,0,1,view.columnCount())
        row += 1
        for values in tasks:
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                view.setItem(row,column,item)
            row += 1


class TaskSettings(QDialog):
    def __init__(self, manager, task, parent):
        super().__init__(parent)
        self.manager,self.task = manager,copy.deepcopy(task)
        self.setWindowTitle(KINDS[task['kind']]+' · 作业范围')
        self.resize(585,460)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        self.name = QLineEdit(task['name'])
        form.addRow('任务名称',self.name)
        self.retry = QCheckBox('正常作业完成后，自动沿原任务补跑一次')
        self.retry.setChecked(task['retry'])
        form.addRow('失败处理',self.retry)
        if task['kind']=='restock':
            self.restock(form)
        else:
            self.stockout(form)
        self.message = label('','muted')
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(button('取消',self.reject))
        row.addWidget(button('确定',self.save,True))
        layout.addLayout(row)

    def restock(self, form):
        from replenishment_plans import Repository
        from new_product_sources import LABELS
        task = self.task
        self.presets = {item['id']:item for item in Repository(self.manager.host.work_repository.path).list()}
        self.days = []
        for i, char in enumerate('一二三四五六日'):
            selector = QComboBox()
            selector.addItem('当日不安排补货',None)
            for key,plan in self.presets.items():
                selector.addItem(f"{plan['name']} · {len(plan['stores'])} 店",key)
            choose(selector, task['presets'].get(str(i), {}).get('id'))
            form.addRow('周'+char,selector)
            self.days.append(selector)
        options = task.get('template', {})
        self.workers = QSpinBox()
        self.workers.setRange(1,4)
        self.workers.setValue(options.get('workers',2))
        lane = QHBoxLayout()
        self.automatic_lanes = __import__('prep_policy').auto_box(self.workers, options.get('automatic_lanes') is True)
        lane.addWidget(self.workers)
        lane.addWidget(self.automatic_lanes)
        form.addRow('同时计算门店数',lane)
        self.catalog_source = QComboBox()
        self.catalog_source.addItem('向聚水潭采集','refresh')
        self.catalog_source.addItem('采用默认仓资料','default')
        choose(self.catalog_source, options.get('catalog_source','refresh'))
        form.addRow('仓资料来源',self.catalog_source)
        self.new_product = {}
        for warehouse in WAREHOUSES:
            selector = QComboBox()
            selector.addItem('沿用补货规则',None)
            for key,title in LABELS.items():
                selector.addItem(title,key)
            choose(selector,options.get('new_product_modes',{}).get(warehouse))
            form.addRow(warehouse+'新品',selector)
            self.new_product[warehouse]=selector

    def stockout(self, form):
        from stockout_repository import Repository
        repository = Repository(self.manager.root)
        self.basis = repository.settings() if repository.path.is_file() else None
        self.mode = QComboBox()
        for key,title in (('both','门店与大仓'),('store','仅门店'),('warehouse','仅大仓')):
            self.mode.addItem(title,key)
        choose(self.mode,self.task['mode'])
        form.addRow('缺货率作业范围',self.mode)
        form.addRow('门店',label(f"已采用供货设置 · {len(self.basis['stores'])} 店" if self.basis else
                                '请先在门店缺货率采用供货设置','muted'))
        self.warehouses = []
        fields = QHBoxLayout()
        for warehouse in WAREHOUSES:
            field = QCheckBox(warehouse)
            field.setChecked(warehouse in self.task['warehouses'])
            fields.addWidget(field)
            self.warehouses.append(field)
        form.addRow('大仓分析',fields)

    def save(self):
        task = self.task
        task.update(name=self.name.text().strip() or KINDS[task['kind']],retry=self.retry.isChecked())
        if task['kind']=='restock':
            task['presets']={str(i):self.presets[field.currentData()] for i,field in enumerate(self.days) if field.currentData()}
            if not task['presets']:
                self.message.setText('请至少为一天选择补货预案')
                return
            options = task.setdefault('template', {})
            if self.automatic_lanes.isChecked():
                options['automatic_lanes'] = True
            else:
                options.pop('automatic_lanes',None)
            options.update(
                workers=self.workers.value(), catalog_source=self.catalog_source.currentData(),
                new_product_modes={wh:field.currentData() for wh,field in self.new_product.items() if field.currentData()})
        else:
            mode = self.mode.currentData()
            selected = [field.text() for field in self.warehouses if field.isChecked()]
            if mode != 'store' and not selected:
                self.message.setText('请勾选要分析的大仓')
                return
            if mode != 'warehouse' and not self.basis:
                self.message.setText('请先保存门店缺货率的供货设置')
                return
            task.update(mode=mode,warehouses=[] if mode=='store' else selected,
                        basis_version=self.basis['version'] if self.basis else None,
                        stores=len(self.basis['stores']) if self.basis and mode!='warehouse' else None)
        self.accept()


class ScheduleEditor(QDialog):
    def __init__(self, manager, parent, existing=None, initial=None):
        super().__init__(parent)
        self.manager,self.existing = manager,existing
        source = copy.deepcopy(existing or {})
        self.tasks = source.get('tasks') or ([initial] if initial else [])
        self.setWindowTitle('配置定时工作台计划')
        self.resize(1100,590)
        layout = QVBoxLayout(self)
        body = QHBoxLayout()
        layout.addLayout(body,1)
        left,right = QVBoxLayout(),QVBoxLayout()
        body.addLayout(left,1)
        body.addLayout(right,2)
        left.addWidget(label('任务清单','section'))
        self.list = QListWidget()
        self.list.setAccessibleName('执行顺序和勾选范围')
        left.addWidget(self.list,1)
        row = QHBoxLayout()
        self.add_selector = QComboBox()
        for key,title in KINDS.items():self.add_selector.addItem(title,key)
        row.addWidget(self.add_selector,1)
        row.addWidget(button('添加任务',self.add))
        left.addLayout(row)
        controls = QHBoxLayout()
        for title,action in (('配置任务',self.edit_task),('上移',lambda:self.move(-1)),
                             ('下移',lambda:self.move(1)),('移除',self.remove)):
            controls.addWidget(button(title,action))
        left.addLayout(controls)
        right.addWidget(label('排队时点和预览','section'))
        form = QFormLayout()
        right.addLayout(form)
        self.name = QLineEdit(source.get('name',''))
        form.addRow('计划名称',self.name)
        self.time = QTimeEdit(QTime.fromString(source.get('time','06:30'),'HH:mm'))
        self.time.setDisplayFormat('HH:mm')
        form.addRow('北京时间',self.time)
        self.kind = QComboBox()
        self.kind.addItem('每周所选日','weekly')
        self.kind.addItem('仅指定日','once')
        choose(self.kind,source.get('kind','weekly'))
        form.addRow('运行日期',self.kind)
        self.date = QDateEdit(QDate.fromString(source.get('date',today()),'yyyy-MM-dd'))
        self.date.setCalendarPopup(True)
        form.addRow('指定日',self.date)
        weekdays = QHBoxLayout()
        self.days = []
        for i,char in enumerate('一二三四五六日'):
            field = QCheckBox(char)
            field.setAccessibleName('周'+char)
            field.setChecked(i in source.get('weekdays',range(6)))
            field.toggled.connect(self.refresh_preview)
            self.days.append(field)
            weekdays.addWidget(field)
        form.addRow('每周执行日',weekdays)
        self.start = QComboBox()
        form.addRow('从哪项开始认领',self.start)
        self.preview = preview_table()
        right.addWidget(self.preview,1)
        self.message = label('','muted')
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(button('取消',self.reject))
        actions.addWidget(button('保存暂不启用',lambda:self.save(False)))
        actions.addWidget(button('保存并启用',lambda:self.save(True),True))
        layout.addLayout(actions)
        self.render(source.get('start'))
        for signal in (self.start.currentIndexChanged,self.kind.currentIndexChanged,self.time.timeChanged,
                       self.date.dateChanged,self.name.textChanged):
            signal.connect(self.refresh_preview)
        self.list.itemChanged.connect(self.enabled)
        self.refresh_preview()

    def render(self,start=None,row=0):
        start = start or self.start.currentData()
        self.list.blockSignals(True);self.start.blockSignals(True)
        self.list.clear();self.start.clear()
        for task in self.tasks:
            item = QListWidgetItem(task['name']+(' · 自动补跑' if task['retry'] else ''))
            item.setFlags(item.flags()|Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if task['enabled'] else Qt.CheckState.Unchecked)
            self.list.addItem(item)
            self.start.addItem(task['name'],task['id'])
        choose(self.start,start)
        self.list.setCurrentRow(min(row,len(self.tasks)-1))
        self.list.blockSignals(False);self.start.blockSignals(False)

    def enabled(self,item):
        self.tasks[self.list.row(item)]['enabled'] = item.checkState()==Qt.CheckState.Checked
        self.refresh_preview()

    def add(self):
        kind = self.add_selector.currentData()
        task = {'id':uuid.uuid4().hex,'name':KINDS[kind],'kind':kind,'enabled':True,'retry':False}
        if kind=='restock':
            task.update(presets={},template={'workers':4,'automatic_lanes':True})
        elif kind=='stockout':
            task.update(mode='both',warehouses=list(WAREHOUSES))
        result = self.configure(task)
        if result:
            self.tasks.append(result)
            self.render(row=len(self.tasks)-1)
            self.refresh_preview()

    def configure(self,task):
        if task['kind']=='report':
            from timed_workbench_ui import PlanEditor
            previous = task.get('spec')
            dialog = PlanEditor(self.manager,None,None,None,previous,False,capture=True,parent=self)
            dialog.retry.setChecked(task['retry'])
            if dialog.exec()!=QDialog.DialogCode.Accepted:return None
            return {**task,'name':dialog.captured['name'],'spec':dialog.captured,'retry':dialog.retry.isChecked()}
        dialog = TaskSettings(self.manager,task,self)
        return dialog.task if dialog.exec()==QDialog.DialogCode.Accepted else None

    def edit_task(self):
        row = self.list.currentRow()
        if row<0:return
        result = self.configure(self.tasks[row])
        if result:
            self.tasks[row] = result
            self.render(row=row)
            self.refresh_preview()

    def move(self,n):
        row = self.list.currentRow()
        if row>=0 and 0<=row+n<len(self.tasks):
            self.tasks[row],self.tasks[row+n]=self.tasks[row+n],self.tasks[row]
            self.render(row=row+n)
            self.refresh_preview()

    def remove(self):
        row = self.list.currentRow()
        if row>=0:
            self.tasks.pop(row)
            self.render(row=row)
            self.refresh_preview()

    def value(self,enabled):
        return {'name':self.name.text(),'time':self.time.time().toString('HH:mm'),'kind':self.kind.currentData(),
                'date':self.date.date().toString('yyyy-MM-dd'),'weekdays':[i for i,field in enumerate(self.days) if field.isChecked()],
                'tasks':self.tasks,'start':self.start.currentData(),'enabled':enabled}

    def refresh_preview(self):
        if not hasattr(self,'message'):return
        try:
            plan = validated(self.value(True),self.manager.repo.clock())
            fill_preview(self.preview,preview_rounds(self.manager,plan))
            self.message.setText(PREVIEW_HINT)
        except (ValueError,OSError,KeyError) as exc:
            fill_preview(self.preview,[])
            self.message.setText(str(exc))

    def save(self,enabled):
        try:
            self.manager.host.scheduled.dispatch.plans.save(self.value(enabled),self.existing)
        except Exception as exc:
            self.message.setText(str(exc))
            return
        self.accept()


class PlansPanel(QWidget):
    def __init__(self, manager, parent):
        super().__init__(parent)
        self.manager,self.rows = manager,[]
        body = QHBoxLayout(self)
        left,right = QVBoxLayout(),QVBoxLayout()
        body.addLayout(left,1)
        body.addLayout(right,2)
        left.addWidget(label('计划','section'))
        self.table = table(['名称','北京时间','下次时点','状态'])
        self.table.itemSelectionChanged.connect(self.show_preview)
        from joined_filter_ui import inspect_grid
        self.joined=inspect_grid('timed.schedules',self,left,self.table,'仅定位 · 启用状态不变')
        left.addWidget(self.table,1)
        row = QHBoxLayout();left.addLayout(row)
        row.addWidget(button('新建计划',lambda:self.edit(),True))
        row.addWidget(button('编辑计划',lambda:self.edit(self.selected())))
        row.addWidget(button('停用计划',self.disable))
        right.addWidget(label('后续计划预览','section'))
        self.preview = preview_table()
        right.addWidget(self.preview,1)
        self.note = label('','muted')
        self.note.setWordWrap(True)
        right.addWidget(self.note)

    def selected(self):
        index = self.table.currentRow()
        return self.rows[index] if 0<=index<len(self.rows) else None

    def refresh(self,force=False):
        try:
            current = self.selected()
            records = self.manager.host.scheduled.dispatch.plans.specs()
            if not force and records==self.rows:return
            self.rows = records
            self.table.blockSignals(True)
            fill(self.table,[(p['name'],p['time'],(p['next_at'] or '—')[:16].replace('T',' '),
                             '已启用' if p['enabled'] else '已停用') for p in records])
            for i,p in enumerate(records):
                if not current or p['id']==current['id']:
                    self.table.selectRow(i);break
            self.table.blockSignals(False)
            if self.joined.plan: self.joined.refresh_rows()
            self.show_preview()
        except Exception as exc:
            self.note.setText(str(exc))

    def show_preview(self):
        rounds = preview_rounds(self.manager,self.selected())
        fill_preview(self.preview,rounds)
        self.note.setText(PREVIEW_HINT if rounds else '请选择已启用的计划查看后续安排')

    def edit(self,existing=None,*,initial=None):
        if not self.manager.host.scheduled.owner or getattr(self.manager.host,'readonly',False):
            self.note.setText('请在持有定时执行权的窗口配置')
            return
        if ScheduleEditor(self.manager,self,existing,initial).exec()==QDialog.DialogCode.Accepted:
            self.refresh(force=True)
            self.manager.poll()

    def disable(self):
        plan = self.selected()
        if not plan:return
        try:
            self.manager.host.scheduled.dispatch.plans.save({**plan,'enabled':False},plan)
            self.refresh(force=True)
        except Exception as exc:
            self.note.setText(str(exc))
