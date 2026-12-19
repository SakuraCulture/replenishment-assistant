"""Read-only archive views. Lightweight projections, no full snapshot in Qt."""
import sqlite3
from contextlib import closing
from PySide6.QtGui import QShortcut,QKeySequence
from PySide6.QtCore import Qt,QAbstractTableModel,QModelIndex,QTimer
from PySide6.QtWidgets import QDialog,QVBoxLayout,QHBoxLayout,QComboBox,QLineEdit,QMessageBox,QWidget
from ui_controls import label,button
from history_read import detail_head, revision_options
from history_trace_audit import AuditDialog

COLUMNS=['商品编码','商品','推荐类型','原模型建议','候选数','签发数','签发金额','原因']

class ArchiveModel(QAbstractTableModel):
    def __init__(self,parent=None):super().__init__(parent);self.rows=[];self.search=[];self.indices=[]
    def replace(self,view):
        self.beginResetModel();self.rows=view['rows'];self.search=view['search'];self.indices=list(range(len(self.rows)));self.endResetModel()
    def filter(self,text):
        self.beginResetModel();self.indices=[i for i,s in enumerate(self.search) if text.lower() in s];self.endResetModel()
    def rowCount(self,parent=QModelIndex()):return 0 if parent.isValid() else len(self.indices)
    def columnCount(self,parent=QModelIndex()):return 0 if parent.isValid() else 8
    def data(self,index,role=Qt.ItemDataRole.DisplayRole):
        if index.isValid() and role in (Qt.ItemDataRole.DisplayRole,Qt.ItemDataRole.ToolTipRole):return self.rows[self.indices[index.row()]][index.column()]
    def headerData(self,s,orientation,role=Qt.ItemDataRole.DisplayRole):
        if role==Qt.ItemDataRole.DisplayRole:return COLUMNS[s] if orientation==Qt.Orientation.Horizontal else self.indices[s]+1


class ArchiveDialog(QDialog):
    """One window and one version-bound product selection."""
    TAB_NAMES = {'overview':0,'signed':1,'lifecycle':2,'audit':3}

    def __init__(self,host,record,initial_tab='overview',sku=''):
        super().__init__(host)
        from PySide6.QtWidgets import QApplication, QFrame
        from daily_desk import Brief, row
        from fulfillment_detail import plain
        from fulfillment_layout import menus
        from history_tasks import HistoryReader
        from history_trace_pages import Overview, SignedProducts
        from history_trace_widgets import STYLE, tabs
        from table_readability import fit_window
        self.host, self.record = host, record
        self.selected = None
        self.disposed = False
        self.sku = sku
        self.pending_scope = None
        self.children_views = {}
        self.pref = getattr(QApplication.instance(),'reading_settings',{}).setdefault('order_trace_workbench',{})
        self.setObjectName('orderTrace')
        self.setStyleSheet(STYLE)
        self.setWindowTitle('订单全生命周期与决策追溯 · 历史签发快照')
        size = self.pref.get('window',[1250,780])
        if not isinstance(size,list) or len(size)!=2 or not all(type(v) is int and v>=420 for v in size):
            size = [1250,780]
        fit_window(self,*size)
        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.setInterval(350)
        self.save_timer.timeout.connect(self.save_preferences)
        path, cache = host.work_repository.path, host.history_reader.cache
        self.reader = HistoryReader(path,cache,self)
        root = QVBoxLayout(self)
        root.setContentsMargins(10,8,10,8)
        root.setSpacing(6)
        self.title = plain(record.get('name',record['store'])+' · '+str(record.get('warehouse') or '历史档案'),'traceTitle')
        self.badge = label('历史签发 · 只读','traceBadge')
        heading = row()
        heading.addWidget(self.title,1)
        heading.addWidget(self.badge)
        root.addLayout(heading)
        self.identity = Brief()
        self.copy = button('复制单号',self.copy_number)
        self.version_menu = menus('历史版本',[])
        self.version_menu.menu().aboutToShow.connect(self.version_choices)
        header = row()
        header.addWidget(self.identity,1)
        header.addWidget(self.copy)
        header.addWidget(self.version_menu)
        root.addLayout(header)
        self.tabs = tabs()
        root.addWidget(self.tabs,1)
        self.overview = Overview(self)
        self.signed = SignedProducts(self)
        self.lifecycle_page = QWidget()
        self.evidence_page = QWidget()
        for widget,title in ((self.overview,'订单总览'),(self.signed,'签发明细'),(self.lifecycle_page,'履约追踪'),
                             (self.evidence_page,'决策依据')):
            self.tabs.addTab(widget,title)
        self.rev = QComboBox(self)
        self.rev.hide()
        for title, revision in revision_options(path,record['day'],record['store'],record.get('warehouse'),
                                                record['revision'],record.get('oid')):
            self.rev.addItem(title,revision)
        self.rev.setCurrentIndex(max(0,self.rev.findData(record['revision'])))
        self.model = ArchiveModel(self)
        self.table = self.signed.table
        self.search = self.signed.search
        self.search.textChanged.connect(lambda _: self.model.filter(self.search.text()))
        footer = QFrame()
        footer.setObjectName('traceFooter')
        layout = QHBoxLayout(footer)
        layout.setContentsMargins(7,4,7,4)
        self.note = Brief('正在读取签发归档')
        layout.addWidget(self.note,1)
        self.archive_export_buttons = []
        for title, kind in [('导出完整计算表','calculation'),('下载商品资料原表','original'),('导出签发明细（内部）','signed')]:
            self.archive_export_buttons.append(button(title,lambda checked=False,k=kind:self.export_archive(k)))
        self.archive_export_btn = self.archive_export_buttons[0]
        self.export_btn = button('导出签发单',self.export,True)
        self.export_btn.setToolTip('导出所查看仓单及版本的完整签发单')
        self.audit_btn = button('查看决策依据',self.audit)
        self.export_menu = menus('资料与导出',[*self.archive_export_buttons,None,self.audit_btn,
                                               ('当时经营资料',self.operating_history),('原始附件',self.show_attachments),('此单操作日志',self.events)])
        layout.addWidget(self.export_menu)
        layout.addWidget(self.export_btn)
        layout.addWidget(button('关闭',self.reject))
        root.addWidget(footer)
        self.tabs.currentChanged.connect(self.load_tab)
        self.rev.currentIndexChanged.connect(self.load)
        self.tabs.setCurrentIndex(self.TAB_NAMES.get(initial_tab,0))
        self.load()

    def operating_history(self):
        if self.selected:
            from operating_data.history import show
            show(self,self.host.work_repository.path,self.selected)

    def copy_number(self):
        from PySide6.QtWidgets import QApplication
        QApplication.clipboard().setText((self.selected or self.record)['number'])

    def queue_save(self):
        if not self.disposed:
            self.save_timer.start()

    def save_preferences(self):
        import display_settings
        if not self.isMaximized():
            self.pref['window'] = [self.width(),self.height()]
        try:
            display_settings.save()
        except OSError:
            pass

    def resizeEvent(self,event):
        super().resizeEvent(event)
        if hasattr(self,'save_timer'):
            self.queue_save()

    def version_choices(self):
        menu = self.version_menu.menu()
        for i in range(self.rev.count()):
            action = menu.addAction(self.rev.itemText(i),lambda checked=False,index=i:self.rev.setCurrentIndex(index))
            action.setCheckable(True)
            action.setChecked(i==self.rev.currentIndex())

    def version_text(self,head):
        return f"V{head.get('child_revision',head['revision']):03d}"

    def load(self):
        if self.disposed:
            return
        self.clear_tabs()
        self.selected = None
        self.export_btn.setEnabled(False)
        self.audit_btn.setEnabled(False)
        for action in self.archive_export_buttons:
            action.setEnabled(False)
        self.signed.replace([])
        self.model.replace({'rows':[],'search':[]})
        self.overview.update_lifecycle(None)
        self.note.update_text('正在读取并校验历史签发…')
        try:
            head = detail_head(self.host.work_repository.path,self.record['day'],self.record['store'],
                               self.record.get('warehouse'),self.rev.currentData(),self.record.get('oid'))
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.failed(str(exc))
            return
        self.reader.request({'kind':'detail','head':head},self.ready,self.failed)

    def ready(self,view):
        if self.disposed:
            return
        self.selected = view['head']
        self.selected['name'] = self.record.get('name',self.record['store'])
        self.products = view['trace']
        if self.sku and not any(p['sku']==self.sku for p in self.products):
            if self.tabs.currentIndex()==3:
                self.pending_search = self.sku
            self.sku = ''
        self.set_identity(self.record.get('status') if self.selected['revision']==self.record['revision'] else None)
        historical = self.selected['revision'] != self.selected.get('current_revision', self.selected['revision'])
        self.badge.setText(('历史签发 ' if historical else '签发 ')+self.version_text(self.selected)+' · 只读')
        self.export_btn.setText('导出历史签发单' if historical else '导出签发单')
        active = not self.selected.get('deleted')
        self.export_btn.setEnabled(active)
        self.audit_btn.setEnabled(True)
        for action in self.archive_export_buttons:
            action.setEnabled(active)
        self.model.replace(view)
        self.model.filter(self.search.text())
        self.signed.replace(self.products)
        self.overview.set_signing(self.selected,view)
        self.note.update_text(self.version_text(self.selected)+' · '+f"{len(self.products):,} 条商品记录"+
                              (' · 已移除记录' if not active else ' · 完整签发单按本仓当前查看版本导出'))
        self.load_tab(self.tabs.currentIndex())

    def set_identity(self,status=None):
        if self.selected:
            self.identity.update_text(self.selected['day']+'  ·  '+self.selected['number']+('  ·  '+status if status else ''))

    def failed(self,message):
        if not self.disposed:
            self.note.update_text('读取失败 · '+message)

    def filter(self):
        self.signed.apply()
        self.model.filter(self.search.text())

    def export(self):
        if self.selected:
            self.host.export_order(self.selected)

    def export_archive(self,kind='calculation'):
        if self.selected:
            self.host.export_archive(self.selected,kind)

    def events(self):
        if self.selected:
            self.host.show_events(self.selected['oid'],self.selected.get('warehouse'))

    def feedback(self):
        if self.selected:
            from feedback_ui import FeedbackDialog
            FeedbackDialog(self,self.host,self.selected).exec()

    def load_tab(self,index):
        self.export_btn.setVisible(index in (0,1))
        if self.selected is None:
            return
        if index in (0,2):
            d = self.lifecycle()
            if index==2:
                d.trace.locate(self.sku)
        elif index==1:
            self.signed.locate(self.sku)
        elif index==3:
            d = self.evidence()
            pending = getattr(self,'pending_search','')
            if pending:
                self.pending_search = ''
                d.product_search.setText(pending)
                match = d.product_model.record(d.product_model.index(0,0))
                if match:
                    self.sku = match['sku']
            d.locate(self.sku, self.pending_scope, reveal=bool(self.pending_scope) and not pending)
            self.pending_scope = None

    def embed(self, page, child, key):
        child.setWindowFlags(Qt.WindowType.Widget)
        layout = page.layout() or QVBoxLayout(page)
        layout.setContentsMargins(0,0,0,0)
        layout.addWidget(child)
        self.children_views[key] = child
        child.show()
        return child

    def lifecycle(self):
        if 1 not in self.children_views:
            from lifecycle_ui import LifecycleDialog
            dialog = LifecycleDialog(self,self.host,self.selected,self.audit,workspace=self)
            self.embed(self.lifecycle_page,dialog,1)
        return self.children_views[1]

    def evidence(self):
        if 2 not in self.children_views:
            self.embed(self.evidence_page,AuditDialog(self,self.host,self.selected,self.products,self.sku,workspace=self),2)
        return self.children_views[2]

    def read_lifecycle(self,dialog):
        self.reader.request({'kind':'trace_lifecycle','head':self.selected},dialog.loaded,
                                 lambda message:self.lifecycle_failed(dialog,message))

    def lifecycle_failed(self,dialog,message):
        self.overview.note.update_text('读取履约事实失败 · '+message)
        dialog.trace.status.update_text('读取失败 · '+message)
        dialog.trace.show_error()

    def open_signed(self,group='all'):
        if group=='moving':
            self.signed.groups.choose('all')
            self.signed.type_filter.setCurrentText('动销补货')
        else:
            self.signed.type_filter.setCurrentIndex(0)
            self.signed.groups.choose(group)
        self.tabs.setCurrentIndex(1)

    def open_lifecycle(self,stage=None):
        if not self.selected:
            return
        self.tabs.setCurrentIndex(2)
        dialog = self.lifecycle()
        dialog.trace.locate(self.sku)
        if hasattr(dialog,'view') and stage in dialog.views and dialog.views[stage].isEnabled():
            dialog.document(stage)

    def open_next(self):
        self.open_lifecycle()

    def open_evidence(self,sku='',scope=None):
        if not self.selected:
            return
        self.sku = sku or self.sku
        self.pending_scope = scope or '决策总览'
        changed = self.tabs.currentIndex()!=3
        self.tabs.setCurrentIndex(3)
        if not changed:
            self.load_tab(3)

    def audit(self):
        pane = self.children_views.get(1) if self.tabs.currentIndex()==2 else None
        self.open_evidence(pane.trace.sku() if pane else self.signed.sku())

    def purchases(self):
        self.open_lifecycle()

    def show_attachments(self):
        if self.selected:
            self.open_evidence(self.sku)
            self.evidence().sources()

    def clear_tabs(self):
        self.reader.cancel()
        for child in self.children_views.values():
            if hasattr(child,'dispose'):
                child.dispose()
            child.hide()
            child.deleteLater()
        self.children_views.clear()

    def dispose(self):
        if self.disposed:
            return
        self.disposed = True
        self.clear_tabs()
        self.reader.shutdown()
        self.save_timer.stop()
        self.save_preferences()

    def done(self,code):
        self.dispose()
        super().done(code)


class EventsDialog(QDialog):
    """Virtual read-only form table; full query export in a background worker."""
    def __init__(self,parent,records,rows=None):
        super().__init__(parent);self.records=records;self.setWindowTitle('归档操作日志明细');self.resize(1180,680);v=QVBoxLayout(self);self.search=QLineEdit();self.search.setPlaceholderText('查询时间、门店、单号、动作或文件名');v.addWidget(self.search);self.note=label('');v.addWidget(self.note)
        from business_ui import grid
        from history_forms import event_rows
        self.rows=rows if rows is not None else event_rows(records,{h['oid']:h for h in parent.orders.headers()} if hasattr(parent,'orders') else {})
        filters=QHBoxLayout();self.day=QComboBox();self.day.addItem('全部日期','');self.action=QComboBox();self.action.addItem('全部操作','')
        for day in dict.fromkeys(r[0][:10] for r in self.rows):self.day.addItem(day,day)
        for action in dict.fromkeys(r[4] for r in self.rows):self.action.addItem(action,action)
        filters.addWidget(self.day);filters.addWidget(self.action);filters.addWidget(label('本页查询操作过程；商品资料和清单请打开对应签发单。','muted'),1);v.addLayout(filters)
        from business_log_views import summary
        shown=[[r[0],r[1],records[i].get('display_name',r[2]),records[i].get('warehouse',''),r[4],summary(records[i]['detail'])] for i,r in enumerate(self.rows)]
        self.table,self.model=grid(self,['时间','补货单号','门店','仓','操作','结果摘要'],shown);self.table.setColumnWidth(5,350)
        for col,width in enumerate((180,245,190,85,110,280)):self.table.setColumnWidth(col,width)
        self.model.tokens=[a+' '+' '.join(str(x) for x in original).lower() for a,original in zip(self.model.tokens,self.rows)]
        from joined_filter_ui import FilterBar, Field, columns
        from joined_fields import fact
        self.joined=FilterBar('trace.events',(*columns(self.model.headers),Field('day','业务日','date'),
                              Field('revision','签发修订','number')),self,table=self.table,compact=True,
                              scope_note='原操作记录 · 不重算')
        def refine(rows, indices):
            day, action = self.day.currentData(),self.action.currentData()
            chosen = [i for i in indices if (not day or self.rows[i][0].startswith(day))
                      and (not action or self.rows[i][4]==action)]
            return self.joined.match(chosen,lambda i:dict(fact(self.joined.fields,rows[i]),
                day=self.records[i].get('day'),revision=self.records[i].get('revision')))
        self.model.refine=refine
        self.joined.changed.connect(self.filter)
        v.addWidget(self.joined)
        v.addWidget(self.table,1);self.search.textChanged.connect(self.filter)
        from PySide6.QtWidgets import QCheckBox
        v.addWidget(label('下方是该事件的原记录范围，汇总可能包含同店两仓；逐仓商品数量请打开关联单据。','muted'))
        self.technical=QCheckBox('展开完整技术字段');v.addWidget(self.technical)
        from business_presenter import HEADERS
        self.detail,self.detail_model=grid(self,HEADERS);self.detail.setColumnWidth(0,330);self.detail.setColumnWidth(3,430);v.addWidget(self.detail,1);self.technical.toggled.connect(self.selection_changed)
        row=QHBoxLayout()
        row.addWidget(label('当前记录关联单据：先查看确切修订，再使用独立导出入口。','muted'));self.open_btn=button('查看当前记录关联单据',lambda:self.open_order(self.table.currentIndex()));row.addWidget(self.open_btn)
        row.addWidget(button('关闭',self.accept));v.addLayout(row);self.filter();self.table.selectionModel().currentRowChanged.connect(self.selection_changed)
        self.table.doubleClicked.connect(self.open_order)
        self.day.currentIndexChanged.connect(self.filter);self.action.currentIndexChanged.connect(self.filter);self.search.setClearButtonEnabled(True)
        self.search_shortcut=QShortcut(QKeySequence('Ctrl+F'),self);self.search_shortcut.activated.connect(self.search.setFocus)
    def selection_changed(self,*_):
        i=self.table.currentIndex().row();valid=0<=i<len(self.model.indices);self.open_btn.setEnabled(valid)
        if valid:
            r=self.records[self.model.indices[i]];self.open_btn.setToolTip(str(r.get('child_number') or r.get('oid'))+f" · V{r['revision']:03d}")
            from business_log_views import detail_rows
            self.detail_model.replace(detail_rows(r['detail'],self.technical.isChecked()))
        else:self.detail_model.replace([])
    def open_order(self,index):
        if not index.isValid():return
        record=self.records[self.model.indices[index.row()]];host=self.parentWidget()
        if not hasattr(host,'work_repository'):return
        with closing(host.work_repository.connect()) as db:row=db.execute('SELECT day,store,number,current FROM normal_orders WHERE oid=?',(record['oid'],)).fetchone()
        if not row:return
        head=dict(zip(('day','store','number','revision'),row));head['oid']=record['oid'];head['warehouse']=record.get('warehouse');head['number']=record.get('child_number',head['number']);d=ArchiveDialog(host,head);d.rev.setCurrentIndex(max(0,d.rev.findData(record['revision'])));d.exec();d.deleteLater()
    def filter(self,*_):
        from business_presenter import title
        self.model.filter(' '.join(title(t) for t in self.search.text().split()))
        self.matches=[self.records[i] for i in self.model.indices];self.note.setText(f'匹配 {len(self.matches)} / {len(self.records)} 条；双击回溯当时签发修订，打开当前记录关联单据后，可导出其确切仓单修订。');self.selection_changed()
    def export(self,kind='calculation'):
        i=self.table.currentIndex().row()
        if i<0:
            QMessageBox.information(self,'请选择记录','点选一条操作记录，导出其对应仓与签发修订的数据。');return
        record=self.records[self.model.indices[i]];host=self.parentWidget()
        if not record.get('warehouse'):return
        with closing(host.work_repository.connect()) as db:
            row=db.execute('SELECT o.day,o.store,o.number,o.current,r.digest,r.saved FROM normal_orders o JOIN normal_revisions r ON o.oid=r.oid WHERE o.oid=? AND r.revision=?',(record['oid'],record['revision'])).fetchone()
            from archive_orders import states,number
            state=states(db).get((record['oid'],record['warehouse']),{'deleted':False,'token':0})
        if not row:return
        head=dict(zip(('day','store','parent_number','current_revision','digest','saved'),row))
        head.update(oid=record['oid'],revision=record['revision'],warehouse=record['warehouse'],number=number(head['parent_number'],record['warehouse']),deleted=state['deleted'],visibility_token=state['token'])
        with closing(host.work_repository.connect()) as db:
            import warehouse_execution
            if warehouse_execution.has_parent(db,record['oid']):
                head=next((h for h in warehouse_execution.heads(db,history=True) if h['oid']==record['oid'] and h['warehouse']==record['warehouse'] and h['revision']==record['revision']),None)
                if head is None:return
                head.update(deleted=state['deleted'],visibility_token=state['token'])
        host.export_archive(head,kind)
