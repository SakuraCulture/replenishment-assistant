"""Desktop workbenches for store targets, opening packages and original purchase receipts."""
import csv
from collections import defaultdict
from datetime import datetime,timedelta
from decimal import Decimal
import getpass
import io
import json
from pathlib import Path

from PySide6.QtCore import QDateTime, QSignalBlocker, QTimer, Qt
from PySide6.QtWidgets import (QCheckBox,QComboBox,QDateTimeEdit,QDialog,QDialogButtonBox,QFileDialog,QFormLayout,QHBoxLayout,
    QHeaderView,QInputDialog,QLabel,QLineEdit,QMessageBox,QPlainTextEdit,QPushButton,QSpinBox,QTabWidget,
    QTableWidget,QTableWidgetItem,QVBoxLayout,QWidget)

import special_plans as sp
import special_reports
import special_schedule
import special_settlement as settle
import special_waves as waves


def button(layout,title,action):
    b=QPushButton(title)
    b.clicked.connect(action)
    layout.addWidget(b)
    return b


def table(titles):
    t=QTableWidget(0,len(titles))
    t.setHorizontalHeaderLabels(titles)
    t.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    t.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    t.horizontalHeader().setStretchLastSection(True)
    return t


def fill(t,data):
    t.setUpdatesEnabled(False)
    try:
        t.setRowCount(len(data))
        for i,row in enumerate(data):
            for j,v in enumerate(row):
                t.setItem(i,j,QTableWidgetItem('' if v is None else str(v)))
    finally:
        t.setUpdatesEnabled(True)


def combo(values):
    c=QComboBox()
    c.addItems(values)
    return c


def file_in(parent,title,pattern='JSON 原件 (*.json)'):
    return QFileDialog.getOpenFileName(parent,title,'',pattern)[0]


def ask(parent,title,message):
    return QMessageBox.question(parent,title,message,QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,
                                QMessageBox.StandardButton.No)==QMessageBox.StandardButton.Yes


def read_file(path):
    return json.loads(Path(path).read_text('utf-8-sig'))


class Editor(QDialog):
    COLUMNS=('store','sku','unit','target')
    def __init__(self,parent,original=None):
        super().__init__(parent)
        self.kind=parent.kind
        self.daily_policy=self.kind=='policy' and (not original or original.get('execution')=='daily')
        self.columns=('store','sku','target') if self.daily_policy else self.COLUMNS
        self.extra={}
        self.setWindowTitle('修订原主单' if original else '新建'+sp.KINDS[self.kind])
        self.resize(810,620)
        layout=QVBoxLayout(self)
        form=QFormLayout()
        self.name=QLineEdit()
        self.stores=QLineEdit()
        self.mode=combo(sp.MODES if self.kind=='policy' else ('固定新增',))
        self.strategy=combo(('覆盖优先','优先配齐'))
        self.start=QLineEdit(sp.now())
        self.end=QLineEdit((datetime.now(sp.BEIJING)+timedelta(days=7)).isoformat(timespec='seconds'))
        self.reason=QLineEdit('首次发布' if not original else '')
        self.wh=combo(('山东仓','河北仓'))
        self.account,self.shop,self.merchant,self.supplier=(QLineEdit() for _ in range(4))
        for label,widget in (('名称',self.name),('门店编码（按优先顺序，以逗号分隔）',self.stores),('目标模式',self.mode),
            ('缺货分配',self.strategy),('北京时间开始',self.start),('截止（不含）',self.end),('供货仓',self.wh),
            ('聚水潭企业编码',self.account),('聚水潭店铺编码',self.shop),('翱象商家编码',self.merchant),
            ('供应商编码',self.supplier),('发布／修订依据',self.reason)):
            form.addRow(label,widget)
        layout.addLayout(form)
        self.lines=QPlainTextEdit(','.join(self.columns)+'\n')
        self.columns_hint=('门店编码、商品编码、目标数量' if self.daily_policy
                           else '门店编码、商品编码、库存单位、目标数量')
        self.lines.setPlaceholderText('每行填写'+self.columns_hint+'。空门店表示全部已选门店。')
        layout.addWidget(QLabel('货盘目标行（CSV，商品编码保留前导零）'
                                 +(' · 数量按 SKU 最小单位填写，旧表不换算' if self.daily_policy else '')))
        layout.addWidget(self.lines)
        row=QHBoxLayout()
        button(row,'读取方案文件',self.load)
        if self.kind=='policy':
            button(row,'下载货盘 CSV 模板',self.save_csv_template)
        button(row,'导入货盘 CSV',self.load_csv)
        layout.addLayout(row)
        self.error=QLabel()
        self.error.setWordWrap(True)
        layout.addWidget(self.error)
        box=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        box.button(QDialogButtonBox.StandardButton.Ok).setText('确认发布')
        box.accepted.connect(self.save)
        box.rejected.connect(self.reject)
        layout.addWidget(box)
        if original:
            self.populate(original)
        elif self.kind == 'opening' and parent.store_scope:
            self.stores.setText(parent.store_scope)
            self.stores.setReadOnly(True)

    def save_csv_template(self):
        filename,_=QFileDialog.getSaveFileName(self,'保存旧货盘模板','政策单_旧货盘.csv','CSV (*.csv)')
        if not filename:return
        path=Path(filename)
        try:
            if not path.suffix:
                path=path.with_suffix('.csv')
                if path.exists():raise ValueError('同名文件已存在，请重新选择')
            if path.suffix.lower()!='.csv':raise ValueError('请使用 .csv 文件名')
            with path.open('w',encoding='utf-8-sig',newline='') as f:
                csv.writer(f).writerow(self.columns)
            self.error.setText('已保存 '+str(path)+'。按列填'+self.columns_hint+'。编码按文本保存。')
        except (OSError,ValueError) as exc:self.error.setText('模板未保存 · '+str(exc))

    def load_csv(self):
        path=file_in(self,'读取货盘','CSV 货盘 (*.csv)')
        if path:
            try:self.lines.setPlainText(Path(path).read_text('utf-8-sig'))
            except Exception as exc:self.error.setText(str(exc))

    def load(self):
        path=file_in(self,'读取专项方案文件')
        if path:
            try:self.populate(read_file(path))
            except Exception as exc:self.error.setText(str(exc))

    def populate(self,data):
        if data['kind']!=self.kind:
            raise ValueError('文件业务类型与当前工作台不符')
        parent = self.parent()
        if self.kind == 'opening' and parent.store_scope and data['stores'] != [parent.store_scope]:
            raise ValueError('方案文件的门店须与当前档案编码一致')
        self.extra=dict(data)
        self.name.setText(data['title'])
        self.stores.setText(','.join(data['stores']))
        self.mode.setCurrentText(data.get('mode','固定新增'))
        self.strategy.setCurrentText(data.get('strategy','覆盖优先'))
        self.start.setText(data['start'])
        self.end.setText(data['end'])
        default=data.get('scope') or data['lines'][0]
        self.wh.setCurrentText(default['warehouse'])
        for key in ('account','shop','merchant','supplier'):
            getattr(self,key).setText(default[key])
        columns=list(dict.fromkeys([*self.columns,*(k for r in data['lines'] for k in r)]))
        buf=io.StringIO(newline='')
        writer=csv.DictWriter(buf,columns)
        writer.writeheader()
        writer.writerows(data['lines'])
        self.lines.setPlainText(buf.getvalue())

    def save(self):
        try:
            lines=[]
            for row in csv.DictReader(io.StringIO(self.lines.toPlainText())):
                row={k:v for k,v in row.items() if v not in ('',None)}
                if None in row:
                    raise ValueError('货盘 CSV 列数与表头不一致')
                for k in ('strict','round_up'):
                    if k in row:row[k]=row[k].lower() in ('true','1','是')
                lines.append(row)
            defaults={**self.extra.get('scope',{}),'warehouse':self.wh.currentText(),
                      **{k:getattr(self,k).text() for k in ('account','shop','merchant','supplier')}}
            self.value={**self.extra,'kind':self.kind,'title':self.name.text(),'scope':defaults,'lines':lines,
                        'stores':[s.strip() for s in self.stores.text().replace('，',',').split(',') if s.strip()],
                        'strategy':self.strategy.currentText(),'mode':self.mode.currentText(),'start':self.start.text(),'end':self.end.text()}
            if self.daily_policy:self.value['execution']='daily'
            sp.normalize(self.value)
            sp.required(self.reason.text(),'发布或修订依据')
            self.accept()
        except Exception as exc:
            self.error.setText(str(exc))


from PySide6.QtCore import QThread


class ClaimWorker(QThread):
    def __init__(self,parent,ticket):
        super().__init__(parent)
        self.path=parent.path
        self.ticket=ticket
        self.result=self.error=None

    def run(self):
        try:self.result=waves.claim(self.path,self.ticket)
        except Exception as exc:self.error=str(exc)


class Desk(QDialog):
    def __init__(self,host,kind,*,legacy_policy=False,embedded=False,store=''):
        super().__init__(host.sections if embedded else host)
        self.embedded=embedded
        self.workspace=None
        if embedded:
            self.setWindowFlags(Qt.WindowType.Widget)
        self.legacy_policy=legacy_policy
        self.host,self.kind,self.path=host,kind,host.work_repository.path
        self.store_scope = store if kind == 'opening' else ''
        self.view=None
        self.claim_worker=None
        self.packages=[]
        self.policy_scope=None
        self.preview_channel='手动'
        self.preview_rows=[]
        self.preview_page=0
        self.setWindowTitle(sp.KINDS[kind]+'工作台')
        from table_readability import fit_window
        if not embedded:
            fit_window(self,1170,740)
        layout=QVBoxLayout(self)
        top=QHBoxLayout()
        self.plans=QComboBox()
        self.plans.setMinimumWidth(155 if kind=='policy' else 210)
        self.plans.setAccessibleName('已发布政策' if kind=='policy' else '已发布主单')
        top.addWidget(self.plans)
        self.new_button=button(top,'新建政策' if embedded else '新建'+sp.KINDS[kind],lambda:self.edit(False))
        self.revise_button=button(top,'修订政策' if embedded else '批准修订',lambda:self.edit(True))
        self.actor=QLineEdit(getpass.getuser())
        self.actor.setMaximumWidth(130)
        self.actor.setAccessibleName('经办人')
        top.addWidget(QLabel('经办人'))
        top.addWidget(self.actor)
        self.on=QCheckBox('启用门店政策' if kind=='policy' else '允许本类专项执行')
        self.on.clicked.connect(self.toggle)
        top.addWidget(self.on)
        if kind=='policy' and not legacy_policy:
            button(top,'刷新工作台',lambda:self.reload(self.plans.currentData(),keep_scope=True))
        else:
            button(top,'刷新原单',self.refresh)
        layout.addLayout(top)
        if self.store_scope:
            scope = QHBoxLayout()
            scope.addWidget(QLabel('当前开业门店 · '+self.store_scope),1)
            button(scope,'查看门店档案',self.open_store_profile)
            layout.addLayout(scope)
        elif kind == 'opening':
            button(top,'查看门店档案',self.open_store_profile)
        if kind=='policy':
            from policy_editor_ui import focus_outline
            focus_outline(self)
            imports=QHBoxLayout()
            if not legacy_policy:
                button(imports,'下载政策导入模板',self.policy_template)
            button(imports,'导入旧方案或货盘',lambda:self.edit(False,legacy=True))
            self.scope_button=button(imports,'安排本轮',self.choose_policy_scope)
            if not legacy_policy:
                button(imports,'定时分配记录',self.timed_records)
            imports.addStretch()
            layout.addLayout(imports)
        self.tabs=QTabWidget()
        layout.addWidget(self.tabs,1)
        page=self.round_page=QWidget()
        p=QVBoxLayout(page)
        toolbar=QHBoxLayout()
        self.confirm_button=button(toolbar,'门店确认',self.confirm)
        if kind=='opening' or legacy_policy:
            button(toolbar,'登记门店快照',self.observe)
        button(toolbar,'采用仓资料',self.stock)
        if kind=='opening' or legacy_policy:
            button(toolbar,'核对快照已含占用',self.stock_inclusion)
        caption='预览本轮' if kind=='opening' or legacy_policy else '计算或继续本轮'
        self.preview_button=button(toolbar,caption,self.preview)
        self.claim_button=button(toolbar,'确认本轮分配',self.claim)
        self.schedule_button=button(toolbar,'设置定时分配' if kind=='policy' and not legacy_policy else '登记定时认领',self.schedule)
        if kind=='opening' or legacy_policy:
            button(toolbar,'运行已到期票据',self.due)
        self.limit=QSpinBox()
        self.limit.setRange(1,30000)
        self.limit.setValue(800)
        if kind=='opening':
            toolbar.addWidget(QLabel('每包款数'))
            toolbar.addWidget(self.limit)
        p.addLayout(toolbar)
        self.round_note=QLabel()
        self.round_note.setWordWrap(True)
        self.round_note.hide()
        p.addWidget(self.round_note)
        self.review_fields=(('store','门店'),('warehouse','仓'),('sku','SKU'),('target','目标'),
                            ('observed','当前持有'),('demand','可新下'),('quantity','本轮'),('hint','待办原因'),
                            ('advice_time','门店资料时间'),('chosen','确认量'),('claimed','已占或已收'),
                            ('before','分配前'),('after','分配后'),('extra','超目标'),('source_row','原行'))
        fields=['原行','门店','仓','SKU','原目标／本版','确认量','已占或已收','门店持有','可新下','分配前','本轮','分配后','超目标','说明']
        if kind=='policy' and not legacy_policy:
            fields=[title for _,title in self.review_fields]
        self.rows=table(fields)
        self.rows.setAccessibleName('目标与本轮分配明细')
        if kind=='policy':
            if not legacy_policy:
                from table_readability import install
                install(self.rows)
            options=QHBoxLayout()
            self.preview_search=QLineEdit()
            self.preview_search.setPlaceholderText('搜索门店、商品或待办原因')
            self.preview_search.setAccessibleName('搜索本轮目标明细')
            self.preview_search.textChanged.connect(self.reset_preview_page)
            options.addWidget(self.preview_search,1)
            self.refresh_selected=button(options,'刷新选中门店并重算',lambda:self.preview_selected(refresh=True))
            self.resume_selected=button(options,'继续选中门店取数',self.preview_selected)
            button(options,'查看关联政策',self.related_policy)
            button(options,'核对仓库存占用',self.stock_inclusion)
            p.addLayout(options)
        from joined_filter_ui import Surfaces
        self.preview_filters=Surfaces(page,p,'special.'+kind,lambda:self.render_preview_rows(self.preview_rows))
        p.addWidget(self.rows,1)
        paging=QHBoxLayout()
        self.preview_prev=button(paging,'上一页',lambda:self.move_preview_page(-1))
        self.preview_next=button(paging,'下一页',lambda:self.move_preview_page(1))
        self.preview_count=QLabel()
        paging.addWidget(self.preview_count)
        p.addLayout(paging)
        self.tabs.addTab(page,'目标与差额' if kind=='policy' else '目标与本轮分配')
        packet=self.packet_page=QWidget()
        p=QVBoxLayout(packet)
        bar=QHBoxLayout()
        button(bar,'聚水潭原任务',self.native_jst)
        button(bar,'采用平台原单明细',self.adopt_original)
        button(bar,'核对聚水潭原件',self.original)
        button(bar,'人工确认付款',self.pay)
        button(bar,'更正本包付款',self.correct_payment)
        button(bar,'撤销未发包',self.release_local)
        if kind=='opening':button(bar,'冻结合并采购',self.freeze)
        button(bar,'翱象采购与收货',self.native_purchase)
        p.addLayout(bar)
        if kind=='policy':
            flow=QHBoxLayout()
            button(flow,'继续所选仓单',self.continue_package)
            flow.addStretch()
            p.addLayout(flow)
        self.orders=table(['轮次','包序','仓单号','供货仓','不同SKU','件数','商品额','线上号','平台原号','原单状态','付款版本']
                          +(['采用版本'] if embedded else [])+(['下一步'] if kind=='policy' else []))
        self.orders.setAccessibleName('本政策轮次和执行仓单')
        if kind=='policy':self.orders.cellDoubleClicked.connect(self.continue_package)
        self.package_filter=None
        if not embedded:
            from joined_filter_ui import inspect_grid,Field
            self.package_filter=inspect_grid('special.packages.'+kind,packet,p,self.orders,
                 '按原包查找 · 办理前选中可见仓单', mapping={
                    0:Field('wave','轮次','number'),1:Field('packet','包序','number'),
                    4:Field('count','不同SKU','number'),6:Field('amount','商品额','money'),
                    7:Field('online','线上号','code'),8:Field('internal','平台原号','code')})
        p.addWidget(self.orders)
        self.tabs.addTab(packet,'轮次与单据' if kind=='policy' else '子单与付款')
        group=self.purchase_page=QWidget()
        p=QVBoxLayout(group)
        bar=QHBoxLayout()
        button(bar,'查看组级收货',self.group_status)
        button(bar,'回读原采购实收',self.native_receipt)
        if self.kind=='policy':button(bar,'登记本仓实收',self.policy_receipt)
        button(bar,'更正已入账实收',self.correct_receipt)
        button(bar,'导出逐行对账',self.export_rows)
        button(bar,'全部经营实绩',self.operating)
        p.addLayout(bar)
        self.detail=QPlainTextEdit()
        self.detail.setReadOnly(True)
        p.addWidget(self.detail)
        self.tabs.addTab(group,'采购、实收与追溯')
        if kind=='policy':
            self.make_policy_list()
        self.status=QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.status.setAccessibleName('当前作业状态')
        self.plans.currentIndexChanged.connect(self.policy_changed)
        if embedded:
            from policy_workspace import PolicyWorkspace
            self.workspace=PolicyWorkspace(self,layout,top,imports)
        self.reload()
        if kind=='policy' and not legacy_policy:
            self.tabs.setCurrentWidget(self.policy_list_page)

    def make_policy_list(self):
        import policy_overview as overview
        from policy_overview_ui import OrderBar
        page=self.policy_list_page=QWidget()
        layout=QVBoxLayout(page)
        options=QHBoxLayout()
        self.policy_search=QLineEdit()
        self.policy_search.setPlaceholderText('按政策名称、门店名称或编码筛选')
        self.policy_search.setAccessibleName('按政策或门店筛选待办')
        options.addWidget(self.policy_search,1)
        self.policy_group=combo(('按政策看进度','按门店看待办'))
        self.policy_group.setAccessibleName('待办分组方式')
        options.addWidget(self.policy_group)
        button(options,'继续处理',self.open_policy)
        button(options,'查看轮次与单据',self.policy_documents)
        self.policy_delete_button=button(options,'删除所选政策',self.delete_selected_policy)
        self.policy_delete_button.setEnabled(False)
        layout.addLayout(options)
        counts=QHBoxLayout()
        self.policy_totals=QLabel()
        self.policy_totals.setWordWrap(True)
        counts.addWidget(self.policy_totals,1)
        self.policy_filter=combo(overview.FILTERS)
        self.policy_filter.setAccessibleName('按政策进度筛选')
        counts.addWidget(self.policy_filter)
        self.show_deleted=QCheckBox('查看已删除政策')
        counts.addWidget(self.show_deleted)
        layout.addLayout(counts)
        self.pending_rows=[]
        self.policy_list=table(overview.HEADERS)
        self.policy_list.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.policy_list.setItemDelegateForColumn(2,OrderBar(self.policy_list))
        self.policy_list.setAccessibleName('政策及门店待办列表')
        self.policy_list.cellDoubleClicked.connect(self.open_policy)
        self.policy_list.itemSelectionChanged.connect(self.update_policy_delete)
        self.show_deleted.toggled.connect(self.change_policy_history)
        self.policy_search.textChanged.connect(self.draw_policy_list)
        self.policy_group.currentIndexChanged.connect(self.draw_policy_list)
        self.policy_filter.currentIndexChanged.connect(self.draw_policy_list)
        layout.addWidget(self.policy_list,1)
        self.policy_note=QLabel()
        self.policy_note.setWordWrap(True)
        layout.addWidget(self.policy_note)
        self.tabs.addTab(page,'政策进度与门店待办')
        self.policy_entries=[]
        self.policy_stats={}
        self.store_entries=[]

    def policy_changed(self):
        self.policy_scope=None
        self.preview_channel='手动'
        self.refresh()

    def draw_policy_list(self):
        import policy_overview as overview
        from policy_overview_ui import decorate
        term=self.policy_search.text().strip().casefold()
        stores=self.policy_group.currentIndex()==1
        headings=(['门店','编码','相关政策','有效期内','未到时段','已到期','目标行'] if stores
                  else overview.HEADERS)
        self.policy_list.setColumnCount(len(headings))
        self.policy_list.setHorizontalHeaderLabels(headings)
        data=self.store_entries if stores else self.policy_entries
        self.pending_rows=[]
        for keys,row,search in data:
            if term not in search:continue
            if not stores:
                stats=self.policy_stats[keys[0]]
                if not overview.includes(stats,self.policy_filter.currentText()):continue
                title,version,window,mode,status,n,_=row
                if self.workspace and self.workspace.time_filter.currentIndex() and status!=self.workspace.time_filter.currentText():
                    continue
                row=(f'{title} · {version}',*overview.cells(stats),status,n,mode,window.replace('T',' '))
            self.pending_rows.append((keys,row))
        if hasattr(self,'overview_filters'):
            from joined_fields import columns
            current=self.overview_filters.show('stores' if stores else 'policies',columns(headings),
                self.policy_list,'在当前政策列表进一步筛选 · 概览按全部政策统计')
            self.pending_rows=current.match_cells(self.pending_rows,lambda entry:entry[1])
        fill(self.policy_list,[row for _,row in self.pending_rows])
        decorate(self,stores)
        active=self.plans.currentData()
        index=next((i for i,(keys,_) in enumerate(self.pending_rows) if active in keys),0)
        if self.pending_rows:
            self.policy_list.selectRow(index)
        self.update_policy_delete()
        if self.workspace:
            self.workspace.overview_state()

    def change_policy_history(self, checked):
        if checked:
            with QSignalBlocker(self.policy_group), QSignalBlocker(self.policy_filter):
                self.policy_group.setCurrentIndex(0)
                self.policy_filter.setCurrentIndex(0)
        self.policy_group.setEnabled(not checked)
        self.reload()

    def deletable_policy(self):
        row=self.policy_list.currentRow()
        if (self.show_deleted.isChecked() or self.policy_group.currentIndex()!=0 or self.claim_worker
                or not self.policy_list.selectedItems() or not 0<=row<len(self.pending_rows)):
            return None
        return self.pending_rows[row][0][0]

    def update_policy_delete(self):
        self.policy_delete_button.setEnabled(self.deletable_policy() is not None)

    def delete_selected_policy(self):
        def action():
            key=self.deletable_policy()
            if key is None:
                return
            from business_ui import run
            version=self.list_versions[key]
            title=self.policy_list.item(self.policy_list.currentRow(),0).text()
            message=(f'删除「{title}」？\n政策编号 {key[:12]}\n\n'
                     '删除后停止这条政策的新增执行，未执行的定时分配会取消。'
                     '已生成的仓单可从「查看已删除政策」查回。')
            if not ask(self,'确认删除政策',message):
                return
            record=run(self,sp.delete_policy,(self.path,key,version,self.actor.text()),'保存政策删除')
            self.reload()
            self.status.setText('已删除政策「'+record['body']['title']+'」')
        self.run(action)

    def policy_controls(self, active, daily=False):
        self.revise_button.setEnabled(active)
        self.confirm_button.setEnabled(active)
        self.preview_button.setEnabled(active or daily)
        for control in (self.claim_button,self.schedule_button,self.scope_button,
                        self.refresh_selected,self.resume_selected):
            control.setEnabled(active and not daily)

    def open_policy(self,*_):
        index=self.policy_list.currentRow()
        if 0<=index<len(self.pending_rows):
            keys,row=self.pending_rows[index]
            if len(keys)>1:
                dialog=QDialog(self)
                dialog.setWindowTitle(row[0]+' · 选择政策')
                layout=QVBoxLayout(dialog)
                options=QComboBox()
                options.setAccessibleName('要继续的政策')
                for key in keys:
                    options.addItem(self.plans.itemText(self.plans.findData(key)),key)
                layout.addWidget(options)
                controls=QHBoxLayout()
                button(controls,'取消',dialog.reject)
                button(controls,'打开所选政策',dialog.accept)
                layout.addLayout(controls)
                if not dialog.exec():
                    return
                key=options.currentData()
            else:
                key=keys[0]
            self.preview_search.clear()
            self.plans.setCurrentIndex(self.plans.findData(key))
            self.show_policy_targets()
            return key

    def policy_documents(self):
        if not self.open_policy():return
        if self.embedded or self.round_note.isHidden():self.tabs.setCurrentWidget(self.packet_page)
        else:self.preview()

    def show_policy_targets(self):
        self.tabs.setCurrentWidget(self.workspace.target_page if self.workspace else self.round_page)
        if not self.workspace:
            self.preview_button.setFocus()

    def reject(self):
        if self.embedded:
            self.tabs.setCurrentWidget(self.policy_list_page)
        else:
            super().reject()

    def select_policy(self,key):
        index=self.plans.findData(key)
        if index>=0:
            self.plans.setCurrentIndex(index)
            self.show_policy_targets()

    def related_policy(self):
        row=self.displayed_policy_row()
        if row and row.get('related_policy'):
            self.select_policy(row['related_policy'])
        else:
            self.status.setText('请选择有「随政策处理」提示的商品行')

    def displayed_policy_row(self):
        i=self.rows.currentRow()
        return self.page_rows[i] if i>=0 and i<len(getattr(self,'page_rows',[])) else None

    def render_preview_rows(self,rows):
        self.preview_rows=rows
        self.reset_preview_page()

    def preview_subset(self,rows):
        from joined_fields import columns,column_key
        from joined_filter import Field
        headers=[self.rows.horizontalHeaderItem(i).text() for i in range(self.rows.columnCount())]
        data=columns(headers,mapping={i:Field(column_key(t),t,'number') for i,t in enumerate(headers)
                     if t in ('原行','原目标／本版','目标','当前持有','可新下','本轮','确认量','已占或已收','分配前','分配后','超目标','门店持有',
                              '目标量','本轮需覆盖','已覆盖','还差多少','阶段数量','可用＋在途','日常基准','签发量','政策净增')})
        bar=self.preview_filters.show(column_key('|'.join(headers)),data,self.rows,'查看目标明细 · 分配仍按原范围')
        return bar.match_cells(rows,self.preview_values)

    def preview_values(self,row):
        if row.get('_policy_round'):
            from policy_round import FIELDS
            return [row.get(k,'—') for k,_ in FIELDS]
        if row.get('auto_warehouse'):row={**row,'warehouse':'随日常'}
        hint=row.get('reason') or ('可执行' if row.get('window_open') else '等待有效时段' if 'quantity' in row else '')
        if self.kind=='policy' and not self.legacy_policy:
            return [hint if k=='hint' else row.get(k) for k,_ in self.review_fields]
        fields=('source_row','store','warehouse','sku','target','chosen','claimed','observed','demand','before','quantity','after','extra')
        return [row.get(k) for k in fields]+[hint]

    def reset_preview_page(self):
        self.preview_page=0
        self.draw_preview_page()

    def move_preview_page(self,delta):
        self.preview_page+=delta
        self.draw_preview_page()

    def draw_preview_page(self):
        term=self.preview_search.text().casefold().strip() if self.kind=='policy' else ''
        filtered=[row for row in self.preview_rows if term in ' '.join(str(row.get(k) or '') for k in ('store_name','store','warehouse','sku','name','goal_type','reason','number','po','round_state','status')).casefold()]
        filtered=self.preview_subset(filtered)
        size=100 if self.kind=='policy' else 200
        self.preview_page=max(0,min(self.preview_page,(len(filtered)-1)//size))
        offset=self.preview_page*size
        self.page_rows=filtered[offset:offset+size]
        fill(self.rows,[self.preview_values(row) for row in self.page_rows])
        self.preview_prev.setEnabled(offset>0)
        self.preview_next.setEnabled(offset+size<len(filtered))
        self.preview_count.setText(f'第 {self.preview_page+1} 页 · 筛选 {len(filtered)} / {len(self.preview_rows)} 行')

    def choose_policy_scope(self):
        from policy_editor_ui import Picker
        if not self.plans.currentData():
            self.status.setText('请先新建或选择一份政策')
            return
        with sp.connection(self.path) as db:
            body=sp.read(db,self.key())
        dialog=QDialog(self)
        dialog.setWindowTitle('安排本轮 · '+body['title'])
        from table_readability import fit_window
        fit_window(dialog,980,670)
        layout=QVBoxLayout(dialog)
        picker=Picker('本轮目标',('门店','供货仓','商品编码','目标量'),dialog,selected_list=False)
        ordered=[(r['id'],(r['store'],r['warehouse'],r['sku'],r['target'])) for r in body['lines'] if Decimal(r['target'])>0]
        warehouses=combo(('全部供货仓',*sp.WAREHOUSES))
        warehouses.setAccessibleName('本轮供货仓筛选')
        picker.filters.addWidget(warehouses)
        picker.predicate=lambda key: warehouses.currentIndex()==0 or picker.keys[key][1]==warehouses.currentText()
        warehouses.currentIndexChanged.connect(picker.rebuild)
        picker.set_rows(ordered)
        picker.select(self.policy_scope if self.policy_scope is not None else (key for key,_ in ordered))
        layout.addWidget(QLabel('勾选本次参与的门店、仓和商品。已发布范围可分轮作业。'))
        layout.addWidget(picker,1)
        buttons=QHBoxLayout()
        button(buttons,'取消',dialog.reject)
        go=button(buttons,'计算所选',dialog.accept)
        layout.addLayout(buttons)
        def enabled():go.setEnabled(bool(picker.checked))
        picker.selection_changed.connect(enabled)
        enabled()
        if dialog.exec() and picker.checked:
            self.policy_scope=list(picker.checked)
            self.preview_channel='手动'
            self.tabs.setCurrentIndex(0)
            self.preview()

    def preview_selected(self,refresh=False):
        row=self.displayed_policy_row()
        if not row:
            self.status.setText('请从本轮明细选中要处理的门店行')
            return
        code=row['store']
        if self.view:
            with sp.connection(self.path) as db:
                completed=db.execute('SELECT 1 FROM special_runs WHERE plan=? AND wave=?',
                                     (self.key(),self.view['view']['wave'])).fetchone()
            if completed:
                self.policy_scope=[r['id'] for r in self.view['view']['rows'] if r['store']==code]
        self.preview(refresh=(code,) if refresh else (),retry=(code,))

    def continue_package(self,*_):
        if not self.packages or self.orders.currentRow()<0:
            return
        hint=self.orders.item(self.orders.currentRow(),self.orders.columnCount()-1).text()
        action={'打开聚水潭原任务':self.native_jst,'核对原单':self.native_jst,
                '人工确认付款':self.pay,'打开翱象采购':self.native_purchase,
                '沿原采购查实收':self.native_receipt}.get(hint)
        if action:
            action()

    def key(self):
        return sp.required(self.plans.currentData(),'已发布主单')

    def run(self,op):
        try:return op()
        except Exception as exc:
            if self.kind=='policy':
                from policy_editor_ui import alert
                alert(self.status,'待核 · '+str(exc))
            else:
                self.status.setText('待核 · '+str(exc))
            return None

    def reload(self,wanted=None,*,keep_scope=False,policy_snapshot=None):
        if policy_snapshot is None:
            history=self.kind=='policy' and self.show_deleted.isChecked()
            data=sp.all_plans(self.path,self.kind,deleted=history)
            if self.store_scope:
                with sp.connection(self.path) as db:
                    data=[item for item in data if self.store_scope in sp.read(db,item[0],item[2])['stores']]
            progress = None
        else:
            data, progress = policy_snapshot
        if not keep_scope or not any(key==wanted for key,_,_ in data):
            self.policy_scope=None
            self.preview_channel='手动'
        self.plans.blockSignals(True)
        self.plans.clear()
        self.list_versions={key:v for key,_,v in data}
        for key,title,v in data:self.plans.addItem(f'{title} · V{v}',key)
        if wanted and self.plans.findData(wanted)>=0:self.plans.setCurrentIndex(self.plans.findData(wanted))
        self.plans.blockSignals(False)
        selected=self.refresh_policy_list(data, progress) if self.kind=='policy' else None
        self.refresh(selected_round=selected)

    def open_store_profile(self):
        code = self.store_scope
        if not code and self.plans.currentData():
            with sp.connection(self.path) as db:
                code, = sp.read(db,self.key())['stores']
        if not code:
            self.status.setText('先选择已有开业主单，或在门店档案选择筹备门店。')
            return
        from store_profile_ui import open_page
        page = open_page(self.host, code)
        self.close()
        if code not in page.snapshot['profiles']:
            page.feedback.update_text(f'该开业门店尚未建档 · {code}')

    def refresh_policy_list(self,data,snapshot=None):
        import policy_overview as overview
        from business_ui import run
        entries=[]
        groups=defaultdict(list)
        current=sp.instant(sp.now())
        from work_repository import Repository
        names=Repository.open_existing(self.path).stores()
        self.policy_stats={}
        selected=None
        if snapshot is not None:
            self.policy_stats, selected = snapshot
        elif data:
            try:
                self.policy_stats,selected=run(self,overview.load,(self.path,data,self.plans.currentData()),'核对政策进度')
            except Exception as exc:
                reason=str(exc) or '请刷新工作台'
                self.policy_stats={key:dict(issue=reason) for key,_,_ in data}
        with sp.connection(self.path) as db:
            for key,title,version in data:
                try:
                    body=sp.read(db,key,version)
                except overview.READ_ERRORS as exc:
                    self.policy_stats[key]=dict(issue=str(exc) or '政策依据待核')
                    entries.append(((key,),(title,f'V{version}','—','—','待核','—','—'),(title+' '+key).casefold()))
                    continue
                if self.show_deleted.isChecked():
                    status='已删除'
                else:
                    state=sp.execution_state(body)
                    status=state if state!='执行中' else ('已到期' if current>=sp.instant(body['end'])
                                                         else '未到时段' if current<sp.instant(body['start']) else '有效期内')
                row=(title,f'V{version}',f'{body["start"][:16]} 至 {body["end"][:16]}',body['mode'],status,len(body['stores']),len(body['lines']))
                for line in body['lines']:
                    if line.get('store_name') and not names.get(line['store'],{}).get('name'):
                        names[line['store']]={'name':line['store_name']}
                search=' '.join([title,key,*body['stores'],*(names.get(code,{}).get('name','') for code in body['stores'])])
                entries.append(((key,),row,search.casefold()))
                counts=defaultdict(int)
                for line in body['lines']:
                    if Decimal(line['target'])>0:
                        counts[line['store']]+=1
                for code, count in counts.items():
                    groups[code].append((key,title,status,count))
        self.policy_entries=entries
        self.store_entries=[]
        for code,policies in sorted(groups.items()):
            name=names.get(code,{}).get('name') or code
            statuses=[entry[2] for entry in policies]
            row=(name,code,len(policies),statuses.count('有效期内'),statuses.count('未到时段'),statuses.count('已到期'),sum(entry[3] for entry in policies))
            self.store_entries.append((tuple(p[0] for p in policies),row,' '.join([code,name,*(p[1] for p in policies)]).casefold()))
        self.draw_policy_list()
        self.policy_note.setText('已删除政策的轮次和仓单仍可查阅。' if self.show_deleted.isChecked() else '')
        if selected is None and self.policy_stats.get(self.plans.currentData(),{}).get('issue'):
            key=self.plans.currentData()
            return key,None,[],self.policy_stats[key]['issue']
        return selected

    def refresh(self,*args,selected_round=None):
        self.view=None
        self.round_note.hide()
        self.packages=[]
        self.orders.setRowCount(0)
        self.rows.setRowCount(0)
        self.preview_rows=[]
        self.page_rows=[]
        self.preview_count.clear()
        self.preview_prev.setEnabled(False)
        self.preview_next.setEnabled(False)
        if self.preview_filters.active is not None:
            self.preview_filters.active.accept(None)
        self.detail.clear()
        if self.workspace:
            self.workspace.bind(None)
        if self.kind=='policy':
            self.policy_controls(False)
        with sp.connection(self.path) as db:
            self.on.setChecked(sp.enabled(db,self.kind))
            if not self.plans.currentData():
                self.status.setText('没有已删除政策。' if self.kind=='policy' and self.show_deleted.isChecked()
                                    else '请新建主单，或读取已有方案文件。')
                return
            key=self.key()
            try:
                body=sp.read(db,key)
            except (ValueError,KeyError,TypeError) as exc:
                self.status.setText('原单依据待核 · '+str(exc))
                return
            if self.kind=='policy' and body['version']!=self.list_versions[key]:
                self.policy_stats[key]=dict(issue='政策已修订，请刷新工作台')
                self.draw_policy_list()
                self.status.setText('政策已修订，请刷新工作台查看新版本')
                return
            self.packages=settle.packages(db,key)
            data=[]
            purchase_tasks={}
            if self.kind=='policy' and self.packages:
                from aoxiang_preview_scope import existing_tasks
                heads=[settle.head(db,p) for p in self.packages]
                purchase_tasks=existing_tasks(self.path,Path(self.path).parent/'aoxiang',heads)
            for p in self.packages:
                obs=sp.latest(db,p['oid'],'原单')
                paid=sp.latest(db,p['oid'],'付款')
                wave, version=db.execute('SELECT wave,version FROM special_runs WHERE run=?',(p['run'],)).fetchone()
                pos=db.execute('SELECT position FROM special_packages WHERE oid=?',(p['oid'],)).fetchone()[0]
                data.append([wave,pos,p['number'],p['scope']['warehouse'],len(p['items']),sum(Decimal(x['quantity']) for x in p['items']),
                             sum(Decimal(x['amount']) for x in p['items']),p['online'],obs['body']['internal'] if obs else '',
                             obs['body']['status'] if obs else ('已撤销未发包' if sp.latest(db,p['oid'],'未发送撤销') else '待回读'),
                             ('原款 V'+str(paid['version'])+' 待人工重核' if obs and paid and (paid['body']['source']!=obs['sha'] or obs['body']['status']=='已取消')
                              else paid['version'] if paid else '待人工核对')])
                if self.kind=='policy':
                    if self.embedded:
                        data[-1].append(f'V{version:03d}')
                    if '撤销' in str(data[-1][9]) or (obs and obs['body']['status']=='已取消'):
                        next_action='核对原仓单'
                    elif settle.policy_received(db,p):
                        next_action='实收已登记'
                    elif paid and obs and paid['body']['source']==obs['sha']:
                        task=purchase_tasks.get((p['oid'],p['scope']['warehouse']),{})
                        next_action='沿原采购查实收' if task.get('state')=='linked' else '打开翱象采购'
                    elif obs:
                        next_action='人工确认付款'
                    elif sp.latest(db,p['oid'],'聚水潭原单回读'):
                        next_action='核对原单'
                    else:
                        next_action='打开聚水潭原任务'
                    data[-1].append(next_action)
            fill(self.orders,data)
            if self.kind=='policy':
                lines=body['lines']
                if not self.legacy_policy:
                    fields=tuple(t for _,t in self.review_fields)
                    if body.get('execution')=='daily':
                        import policy_round
                        from business_ui import run
                        fields=tuple(t for _,t in policy_round.FIELDS)
                        if selected_round and selected_round[:2]==(key,body['version']):
                            lines,summary=selected_round[2:]
                        else:
                            try:
                                if selected_round and selected_round[1] is None:raise ValueError(selected_round[3])
                                events=run(self,policy_round.records,(self.path,body,True),'核对本轮分配') if sp.exists(db,'daily_policy_orders') else []
                                lines,summary,stats=policy_round.snapshot(body,events)
                            except Exception as exc:
                                lines,summary,stats=policy_round.snapshot(body,[],str(exc) or '请刷新工作台')
                            self.policy_stats[key]=stats
                            self.draw_policy_list()
                        self.round_note.setText(summary+'\n关联前按最新阶段暂计差额。核对并关联 PO 即分配完毕，待提交也算。差额按采购数量算，实收单独登记。')
                        self.round_note.show()
                    self.rows.setColumnCount(len(fields))
                    self.rows.setHorizontalHeaderLabels(fields)
                    self.rows.reading_controller.schedule()
                self.render_preview_rows(lines)
            else:
                self.render_preview_rows(body['lines'])
            suffix='目标明细可筛选和翻页，逐行导出含全量。'
            self.status.setText(f"主单 {key} · V{body['version']} · {len(body['lines'])} 个目标行 · {len(data)} 张仓单。"+suffix)
            if self.kind=='policy':
                daily=body.get('execution')=='daily'
                self.confirm_button.setVisible(body['mode']!=sp.LINE_PLAN and not self.embedded)
                self.preview_button.setText('查看日常政策进度' if daily else '预览本轮' if self.legacy_policy else '计算或继续本轮')
                deleted=sp.is_deleted(db,key)
                self.policy_controls(not deleted,daily)
                self.confirm_button.setEnabled(not deleted and body['mode']!=sp.LINE_PLAN)
                state=sp.execution_state(body)
                if state!='执行中':
                    for control in (self.claim_button,self.schedule_button,self.scope_button,self.refresh_selected,self.resume_selected):
                        control.setEnabled(False)
                    self.preview_button.setEnabled(daily)
                for b in (self.claim_button,self.schedule_button,self.scope_button,self.refresh_selected,self.resume_selected):
                    b.setVisible(not daily)
                if daily:
                    self.status.setText(('已启用' if self.on.isChecked() else '未启用')+' · '+body['title']+
                        ' · V'+str(body['version'])+' · '+(summary if not self.legacy_policy else '随日常补货执行'))
                if deleted:
                    self.status.setText('已删除 · '+body['title']+f" · V{body['version']} · 可查阅原单据")
                if self.workspace:
                    self.workspace.bind(body)
            if self.package_filter and self.package_filter.plan:
                self.package_filter.refresh_rows()
                self.orders.setCurrentCell(-1,-1)
            elif data:self.orders.selectRow(0)

    def toggle(self,checked):
        message='新政策随日常作业执行，旧独立政策仍沿原任务处理。确认启用？' if self.kind=='policy' else '允许本类专项认领库存？'
        if not checked or ask(self,'确认启用执行',message):
            sp.set_enabled(self.path,self.kind,checked)
        self.refresh()

    def policy_template(self):
        from policy_editor_ui import download_template
        options={'逐店明细 · 每家门店、每款分别填类型和数量':True,
                 '商品清单 · 每款填每店默认数量，再选店':False}
        name,ok=QInputDialog.getItem(self,'下载政策导入模板',
                                     '新建政策可在「选品填量」导入。旧模板可在修订原政策时下载。',list(options),0,False)
        if ok:
            download_template(self,self.status,sp.LINE_PLAN,detail=options[name])

    def edit(self,revision,legacy=False,import_first=False,draft_version=None):
        def action():
            body=None
            if revision:
                key=self.key()
                if self.embedded and self.tabs.currentWidget() is self.policy_list_page:
                    key=self.deletable_policy()
                    if not key:return
                with sp.connection(self.path) as db:body=sp.read(db,key)
            if self.kind=='policy' and (body and body['mode']==sp.LINE_PLAN or
                    not legacy and not self.legacy_policy and (not body or body.get('policy_editor'))):
                from daily_plan_editor import DailyPlanEditor
                from policy_editor_ui import PolicyEditor
                from policy_targets import Catalog
                editor=DailyPlanEditor if not body or body['mode']==sp.LINE_PLAN else PolicyEditor
                if self.embedded and editor is DailyPlanEditor:
                    from policy_workbench_editor import PolicyWorkbenchEditor
                    editor=PolicyWorkbenchEditor
                    if getattr(self.host,'production_tasks',None):
                        return self.open_policy_edit(editor, Catalog, body, import_first, draft_version)
                from business_ui import run
                def load_catalog(path, progress, cancel):
                    progress('读取本地商品与门店资料')
                    return Catalog(path)
                catalog=run(self,load_catalog,(self.path,),'读取政策配置') if self.embedded else Catalog(self.path)
                dialog=editor(self,catalog,body)
            else:
                dialog=Editor(self,body)
            legacy_draft=None
            if self.embedded and body and body['mode']!=sp.LINE_PLAN:
                from policy_workspace import legacy_draft_controls
                legacy_draft=legacy_draft_controls(self,dialog,body)
            if import_first:
                from PySide6.QtCore import QTimer
                QTimer.singleShot(0,lambda:dialog.import_file(True))
            if draft_version is not None:
                with sp.connection(self.path) as db:
                    historical=sp.read(db,body['plan'],draft_version)
                dialog.load_previous_targets(historical)
            if dialog.exec():
                if self.kind=='policy' and not body:dialog.value['execution']='daily'
                value=dialog.value
                if body:
                    value.setdefault('execution_state',sp.execution_state(body))
                if body and self.embedded and body['mode']!=sp.LINE_PLAN:
                    from policy_workspace import approve_legacy
                    if not approve_legacy(self,body,value,dialog.reason.text(),draft=legacy_draft):
                        return
                def commit(path, progress, cancel):
                    progress('保存正式政策版本')
                    from runtime_support import checkpoint
                    checkpoint(cancel)
                    return sp.publish(path,value,actor,plan=body['plan'] if body else None,
                                      expected=body['version'] if body else 0,reason=reason,
                                      draft=draft)
                actor,reason,draft=self.actor.text(),dialog.reason.text(),getattr(dialog,'draft_token',None)
                if legacy_draft and legacy_draft['record']:
                    draft=legacy_draft['key'],legacy_draft['record']['sha']
                if self.embedded:
                    from business_ui import run
                    key=run(self,commit,(self.path,),'批准修订' if body else '发布政策')
                else:
                    key=commit(self.path,lambda _:None,None)
                if self.kind=='policy' and self.show_deleted.isChecked():
                    with QSignalBlocker(self.show_deleted):
                        self.show_deleted.setChecked(False)
                    self.policy_group.setEnabled(True)
                self.reload(key)
                if self.kind=='policy' and not self.legacy_policy:
                    self.show_policy_targets()
        self.run(action)

    def open_policy_edit(self, editor, catalog_type, body, import_first, draft_version):
        from PySide6.QtWidgets import QApplication
        host, center = self.host, self.host.production_tasks
        key = ('policy-editor', body['plan'] if body else None, body['version'] if body else 0)
        loaded = {}
        actor = self.actor.text()

        def publish(dialog):
            value, reason, draft = dialog.value, dialog.reason.text(), dialog.draft_token
            if not body:
                value['execution'] = 'daily'

            def commit(progress, cancel):
                from runtime_support import checkpoint
                checkpoint(cancel)
                return sp.publish(self.path,value,actor,plan=body['plan'] if body else None,
                                  expected=body['version'] if body else 0,reason=reason,draft=draft)

            def show_saved():
                host.show_section(host.sections.indexOf(self))
                if loaded.get('saved'):
                    self.reload(loaded['saved'])
                    self.show_policy_targets()

            selected = self.plans.currentData()
            store = self.store_scope
            refresh_key = body['plan'] if body else selected

            def same_selection():
                return (not center.closing and not host.closing and self.store_scope == store
                        and not self.show_deleted.isChecked() and self.plans.currentData() == refresh_key)

            def saved(plan):
                loaded['saved'] = plan
                if not same_selection():
                    return

                def snapshot(progress, cancel):
                    import policy_overview

                    data = sp.all_plans(self.path, 'policy')
                    if store:
                        with sp.connection(self.path) as db:
                            data = [item for item in data if store in sp.read(db,item[0],item[2])['stores']]
                    return data, policy_overview.load(self.path, data, plan, progress, cancel)

                def refresh(result):
                    if same_selection() and any(item[0] == plan for item in result[0]):
                        self.reload(plan, keep_scope=True, policy_snapshot=result)
                        if not body and self.isVisible() and QApplication.activeWindow() in (None, host, self):
                            self.show_policy_targets()

                center.submit(snapshot, (), '更新已批准的政策', scope=value['title'],
                              success=refresh, route=show_saved)

            center.submit(commit, (), '批准修订' if body else '发布政策', scope=dialog.name.text(),
                          route=show_saved, success=saved,
                          outcome=lambda _:('COMPLETE','政策版本已保存，可查看正式目标'))

        def create():
            dialog = editor(self, loaded['catalog'], body)
            dialog.parallel_workflow = True
            dialog.protect_editor_while_waiting = True
            dialog.return_task = reopen
            dialog.task_scope = body['title'] if body else '新建政策'
            if draft_version is not None:
                dialog.load_previous_targets(loaded['historical'])
            if import_first:
                QTimer.singleShot(0,dialog,lambda:dialog.import_file(True))
            dialog.accepted.connect(lambda:publish(dialog))
            return dialog

        def reopen():
            if 'catalog' in loaded or key in center.views:
                return center.show_view(key, create)

        def read(progress, cancel):
            value = {'catalog': catalog_type(self.path)}
            if draft_version is not None:
                with sp.connection(self.path) as db:
                    value['historical'] = sp.read(db,body['plan'],draft_version)
            return value

        def ready(value):
            loaded.update(value)
            active = QApplication.activeWindow()
            if (self.isVisible() and active in (None, host, self)
                    and not QApplication.activeModalWidget() and not center.closing):
                reopen()

        if key in center.views:
            return reopen()
        return center.submit(read, (), '读取政策配置',scope=body['title'] if body else '新建政策',
                             key=key,route=reopen,success=ready)

    def observe(self):
        def action():
            file=file_in(self,'读取同一门店时点快照')
            if file:
                sp.observe(self.path,self.key(),read_file(file))
                self.refresh()
                self.status.setText('门店快照已登记')
        self.run(action)

    def stock(self):
        def action():
            import warehouse_catalog
            wh,ok=QInputDialog.getItem(self,'选择供货仓','本份原件所属仓',warehouse_catalog.WAREHOUSES,0,False)
            if not ok:return
            file=file_in(self,'读取本仓原商品资料','Excel 原件 (*.xlsx)')
            if not file:return
            repo=warehouse_catalog.Repository(Path(self.path).parent)
            before=repo.current_digest(wh)
            new=warehouse_catalog.import_catalog(file,wh)
            if ask(self,'采用当前仓资料',f"{wh} · {len(new['items'])} 款 · {new['revision']}"):
                repo.save(new,expected_digest=before)
                self.status.setText('已采用 '+wh+' 新资料，原预览须复核差额')
        self.run(action)

    def stock_inclusion(self):
        def action():
            file=file_in(self,'读取仓快照已含代次原件')
            if file and ask(self,'核对仓快照已含占用','按原仓资料摘要和逐 SKU 原代次记录已含量？'):
                count=settle.note_stock_inclusion(self.path,file,self.actor.text())
                self.status.setText('已登记 '+str(count)+' 项快照占用口径，请重做预览')
        self.run(action)

    def confirm(self):
        def action():
            file=file_in(self,'读取门店确认原件')
            if file:
                value=read_file(file)
                if value['plan']!=self.key():raise ValueError('门店回复不属于所选主单')
                seq=sp.confirm(self.path,self.key(),value['version'],value['store'],value['quantities'],self.actor.text())
                self.refresh()
                self.status.setText(f'已保存门店确认 V{seq}')
        self.run(action)

    def preview(self,*,refresh=(),retry=()):
        def action():
            with sp.connection(self.path) as db:body=sp.read(db,self.key())
            if body.get('execution')=='daily':
                from daily_policy_ui import progress
                return progress(self,body)
            if self.kind=='policy' and not self.legacy_policy:
                self.view=None
                from business_ui import run
                from policy_calculation import preview
                manager=getattr(self.host,'aoxiang_workflows',None)
                def calculate(path,key,scope,progress,cancel):
                    return preview(path,manager,key,scope,progress=progress,cancel=cancel,refresh=refresh,retry=retry,channel=self.preview_channel)
                ticket=run(self,calculate,(self.path,self.key(),self.policy_scope),'计算所选政策门店')
            else:
                ticket=waves.preview(self.path,self.key(),limit=self.limit.value())
            self.view=ticket
            v=ticket['view']
            self.render_preview_rows(v['rows'])
            qty=sum(Decimal(r['quantity']) for r in v['rows'])
            pending=sum(bool(r.get('reason')) for r in v['rows'])
            self.status.setText(f"第 {v['wave']} 轮预览 · {len(v['rows'])} 行 · 本轮 {qty} · {len(v['packets'])} 张仓单 · 有提示 {pending} 行")
        self.run(action)

    def claim(self):
        def action():
            if self.claim_worker:return
            if not self.view:raise ValueError('请先预览本轮')
            packets=self.view['view']['packets']
            if not packets:raise ValueError('本轮无可执行行，请查看逐行原因')
            details='按本轮预览生成 '+str(len(packets))+' 张仓单并占用库存。'
            if not ask(self,'确认本轮分配',details):return
            worker=ClaimWorker(self,self.view)
            self.claim_worker=worker
            if self.kind=='policy':
                self.update_policy_delete()
            self.status.setText('正在核对原轮次与库存…')
            def finish():
                self.claim_worker=None
                if self.kind=='policy':
                    self.update_policy_delete()
                if worker.error:
                    self.status.setText('待核 · '+worker.error)
                else:
                    original=self.view
                    self.refresh()
                    if self.kind=='policy' and not self.legacy_policy:
                        self.view=original
                        self.tabs.setCurrentIndex(1)
                    self.status.setText('原轮次已登记 '+str(len(worker.result))+' 张执行仓单')
                worker.deleteLater()
            worker.finished.connect(finish)
            worker.start()
        self.run(action)

    def closeEvent(self,event):
        if self.claim_worker:
            event.ignore()
        else:super().closeEvent(event)

    def schedule(self):
        def action():
            if not self.view:raise ValueError('先核对本轮预览')
            if self.kind!='policy' or self.legacy_policy:
                if ask(self,'登记定时认领','在有效时段内依本次确认的预览认领本轮库存？'):
                    special_schedule.register(self.path,self.view)
                    self.status.setText('已登记原轮次定时票据')
                return
            view=self.view['view']
            if not view['packets']:
                raise ValueError('本轮没有可安排的仓单，请查看逐行原因')
            with sp.connection(self.path) as db:
                body=sp.read(db,view['plan'],view['version'])
            start=max(sp.instant(body['start']),sp.instant(sp.now()),*(
                sp.instant(row['start']) for row in view['rows'] if Decimal(row['quantity']) and row.get('start')))
            dialog=QDialog(self)
            dialog.setWindowTitle('设置定时分配')
            form=QFormLayout(dialog)
            stores=len({p['scope']['store'] for p in view['packets']})
            note=QLabel(f"第 {view['wave']} 轮 · {stores} 家门店 · {len(view['packets'])} 张执行仓单。"
                        '到点自动核对，数量或范围变化时留待复核。')
            note.setWordWrap(True)
            form.addRow(note)
            clock=QDateTimeEdit(QDateTime(start.replace(tzinfo=None)))
            clock.setDisplayFormat('yyyy-MM-dd HH:mm:ss')
            clock.setCalendarPopup(True)
            caption=QLabel('触发时间（北京时间）')
            caption.setBuddy(clock)
            clock.setAccessibleName(caption.text())
            form.addRow(caption,clock)
            issue=QLabel()
            issue.setWordWrap(True)
            form.addRow(issue)
            controls=QHBoxLayout()
            button(controls,'取消',dialog.reject)
            def save():
                try:
                    special_schedule.register(self.path,self.view,due=clock.dateTime().toString('yyyy-MM-ddTHH:mm:ss'))
                except (ValueError,RuntimeError) as exc:
                    issue.setText(str(exc))
                    return
                dialog.accept()
            button(controls,'确认定时分配',save)
            form.addRow(controls)
            if dialog.exec():
                self.status.setText(f"已登记第 {view['wave']} 轮定时分配")
        self.run(action)

    def timed_records(self):
        def action():
            records=special_schedule.records(self.path,self.key())
            with sp.connection(self.path) as db:
                adopted=dict(db.execute('SELECT wave,version FROM special_runs WHERE plan=?',(self.key(),)))
            dialog=QDialog(self)
            dialog.setWindowTitle('定时分配记录')
            from table_readability import fit_window
            fit_window(dialog,960,550)
            layout=QVBoxLayout(dialog)
            listing=table(['轮次','原安排版本','实际采用','时间（北京时间）','状态','处理结果'])
            listing.setAccessibleName('定时分配记录列表')
            for i,width in enumerate((60,95,95,185,95)):
                listing.setColumnWidth(i,width)
            fill(listing,[(wave,f"V{doc['view']['version']:03d}",f'V{adopted[wave]:03d}' if state=='已处理' and wave in adopted else '—',
                           doc.get('due','政策起始时间')[:19].replace('T',' '),state,message)
                          for wave,doc,state,message in records])
            from joined_filter_ui import inspect_grid
            dialog.joined=inspect_grid('special.timing',dialog,layout,listing,'仅查找 · 复核仍按原轮次')
            layout.addWidget(listing,1)
            note=QLabel('选择待复核项，可按原范围读取最新资料并确认差额。' if records else '当前政策没有定时分配记录。')
            note.setWordWrap(True)
            layout.addWidget(note)
            buttons=QHBoxLayout()
            button(buttons,'关闭',dialog.reject)
            review=button(buttons,'复核所选原范围',dialog.accept)
            def stage():
                pos=listing.currentRow()
                review.setEnabled(pos>=0 and records[pos][2]=='待复核')
                if pos>=0 and records[pos][3]:
                    note.setText(records[pos][3])
            listing.itemSelectionChanged.connect(stage)
            if records:listing.selectRow(0)
            stage()
            layout.addLayout(buttons)
            if dialog.exec():
                wave,doc,_,_=records[listing.currentRow()]
                with sp.connection(self.path) as db:
                    body=sp.read(db,self.key())
                    from policy_calculation import next_wave
                    current_wave=next_wave(db,self.key())
                if wave!=current_wave:
                    raise ValueError('原轮次已分配，可查看原记录。')
                sp.require_executable(body)
                from special_schedule import review_scope
                self.policy_scope=review_scope(body,doc['view'])
                self.preview_channel='定时'
                self.tabs.setCurrentWidget(self.round_page)
                self.preview()
        self.run(action)

    def due(self):
        self.run(lambda:self.status.setText(str(special_schedule.dispatch(self.path)) or '未到认领时段'))

    def selected(self):
        pos=self.orders.currentRow()
        if pos<0 or pos>=len(self.packages) or self.orders.isRowHidden(pos):raise ValueError('请先在子单列表选择原包')
        return self.packages[pos]

    def original(self):
        def action():
            p=self.selected()
            file=file_in(self,'读取逐 SKU 原平台核对件')
            if file and ask(self,'核对原单逐行证据',p['number']+' · 以所选原件核对平台实配、取消及可释放余量？'):
                settle.receive_original(self.path,p['oid'],file,self.actor.text())
                self.refresh()
        self.run(action)

    def adopt_original(self):
        def action():
            p=self.selected()
            if ask(self,'采用已回读的原单',p['number']+' · 核对本包当前平台状态、实配明细及凭证？'):
                settle.receive_original(self.path,p['oid'],None,self.actor.text())
                self.refresh()
        self.run(action)

    def release_local(self):
        def action():
            p=self.selected()
            reason,ok=QInputDialog.getText(self,'撤销未发包',p['number']+' · 已核实未发送，填写撤销依据')
            if ok and ask(self,'撤销本包未发占用',p['number']+' · 仅释放该原代次的剩余占用？'):
                with sp.connection(self.path,True) as db:settle.release_unsubmitted(db,p['oid'],self.actor.text(),reason)
                self.refresh()
        self.run(action)

    def pay(self):
        def action():
            p=self.selected()
            with sp.connection(self.path) as db:obs=sp.latest(db,p['oid'],'原单')
            if not obs:raise ValueError('先回读或核对当前聚水潭原单')
            v=obs['body']
            qty=sum(Decimal(r['quantity']) for r in v['rows'])
            amount=sum(Decimal(r['amount']) for r in v['rows'])
            if ask(self,'人工确认本版付款',f"{p['number']} · {v['internal']} · 原单版本 {obs['version']} · {qty} 件 · 商品 {amount} 元 · 运费 {v.get('freight',0)} · 调整 {v.get('adjustment',0)}。已核款并确认登记？"):
                settle.payment(self.path,p['oid'],obs['sha'],self.actor.text())
                self.refresh()
        self.run(action)

    def freeze(self):
        def action():
            if self.kind!='opening':raise ValueError('政策仓单使用原采购入口')
            f=settle.freeze(self.path,self.selected()['oid'],self.actor.text())
            v=f['body']
            self.detail.setPlainText(json.dumps({k:v[k] for k in ('id','scope','total_quantity','total_amount','payment_total_amount','freight','adjustment','rounding_delta','inputs')},ensure_ascii=False,indent=2))
            self.tabs.setCurrentIndex(2)
            self.status.setText(f"采购预览 V{f['version']} · {len(v['inputs'])} 张来源单 · {v['total_quantity']} 件 · {v['total_amount']} 元")
        self.run(action)

    def correct_payment(self):
        def action():
            p=self.selected()
            file=file_in(self,'读取本包付款金额更正')
            if not file:return
            data=read_file(file)
            with sp.connection(self.path) as db:
                obs=sp.latest(db,p['oid'],'原单')
                paid=sp.latest(db,p['oid'],'付款')
            if not obs or not paid or (data.get('internal'),data.get('online'))!=(obs['body']['internal'],p['online']):
                raise ValueError('更正须对应原包、内部单号及现有付款版本')
            if ask(self,'人工复核本包金额',f"{p['number']} · 付款 V{data['version']} · {data['reason']} · 确认修改本包金额？"):
                settle.payment(self.path,p['oid'],obs['sha'],self.actor.text(),amounts=data['amounts'],reason=data['reason'],expected=data['version'])
                self.refresh()
        self.run(action)

    def native_jst(self):
        def action():
            from jst_auto_order import prepare
            from jst_auto_order_ui import open_background_orders
            p=self.selected()
            with sp.connection(self.path) as db:
                h=settle.head(db,p)
            result=prepare(self.path,[{'gid':p['gid'],'head':h}])
            open_background_orders(self,self.host,result['ready'],result['failed'])
            self.refresh()
        self.run(action)

    def native_purchase(self):
        def action():
            from aoxiang_purchase_ui import open_purchase
            with sp.connection(self.path) as db:h=settle.head(db,self.selected())
            open_purchase(self,self.host,h)
        self.run(action)

    def native_receipt(self):
        def action():
            from aoxiang_receipt_ui import open_receipts
            with sp.connection(self.path) as db:h=settle.head(db,self.selected())
            open_receipts(self,self.host,settle.resolve_head(self.path,h))
        self.run(action)

    def policy_receipt(self):
        def action():
            from lifecycle_ui import import_document
            p=self.selected()
            with sp.connection(self.path) as db:h=settle.head(db,p)
            import_document(self,self.host,'receipt',h)
            self.refresh()
        self.run(action)

    def group_status(self):
        def action():
            p=self.selected()
            group=settle.group_id(p)
            with sp.connection(self.path) as db:
                effect=settle.effect_for(db,group)
                result=sp.latest(db,group,'正式实收')
                ack=sp.latest(db,group,'原平台回执')
            if result:
                b=result['body']
                value={'原采购号':b['original'],'实收版本':result['version'],'首次入账回执':ack['body'] if ack else '待核',
                    '实际件数':str(sum(Decimal(r['quantity']) for r in b['rows'])),'待认领件数':str(sum(Decimal(r['pending']) for r in b['rows']))}
            else:value={'原采购任务':effect,'状态':'待原采购实收' if effect else '待上传'}
            self.detail.setPlainText(json.dumps(value,ensure_ascii=False,indent=2))
        self.run(action)

    def correct_receipt(self):
        def action():
            group=settle.group_id(self.selected())
            file=file_in(self,'读取原采购实收更正')
            if not file:return
            data=read_file(file)
            if not ask(self,'确认实收更正',f"原采购 {data['original']} · V{data['version']} · {data['reason']}"):return
            with sp.connection(self.path,True) as db:
                _,sha=settle.note_file(db,file)
                settle.post(db,group,data['task'],data['original'],data['rows'],sha,self.actor.text(),
                            correction={'version':data['version'],'reason':data['reason']})
            self.group_status()
        self.run(action)

    def export_rows(self):
        def action():
            path=QFileDialog.getSaveFileName(self,'保存完整逐行对账','专项逐行对账.csv','CSV (*.csv)')[0]
            if path:
                rows=special_reports.export(self.path,self.key(),path,view=self.view['view'] if self.view else None)
                self.status.setText(f'已导出 {len(rows)} 行 · {path}')
        self.run(action)

    def operating(self):
        def action():
            with sp.connection(self.path) as db:value=special_reports.operating(db)
            self.detail.setPlainText(json.dumps(value,ensure_ascii=False,indent=2))
            self.status.setText('当前有效付款与实收，按仓单或原采购组取一次')
        self.run(action)


def open_desk(host,kind,*,store=''):
    if kind=='policy':
        desk=getattr(host,'policy_workspace',None)
        if desk is None:
            desk=host.policy_workspace=Desk(host,kind,embedded=True)
            host.sections.addWidget(desk)
            desk.tabs.setCurrentWidget(desk.policy_list_page)
        host.show_section(host.sections.indexOf(desk))
        return desk
    desk=Desk(host,kind,store=store)
    desk.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    desk.show()
    desk.raise_()
    return desk
