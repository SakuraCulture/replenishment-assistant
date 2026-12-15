"""Layered historical decision evidence for the selected SKU."""
from PySide6.QtCore import QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QLineEdit,
                               QMenu, QProgressBar, QStackedWidget, QToolButton, QVBoxLayout, QWidget)

import display_settings
import export_locations
from business_ui import grid
from console_layout import ResponsiveGrid
from daily_desk import Brief, Sections, panel, row, scroll_pane
from fulfillment_detail import plain
from history_tasks import HistoryReader
from history_trace import GROUPS
from history_trace_pages import choose_product, searchbox
from history_trace_widgets import (QuantityBars, RecordModel, RecordTable, STYLE, Threshold,
                                   compact_layout, dropdown, show_value, tool, value_band)
from table_readability import fit_window
from ui_controls import button


SCOPE_GROUPS = (
    ('需求与库存', ('商品建议与销量库存',)),
    ('参数与规则', ('当时参数','完整参数与技术资料')),
    ('签发前调整', ('签发前调整',)),
    ('当时商品资料', ('当时商品资料快照','当时新品清单')),
    ('完整计算依据', ('商品完整计算依据',)),
    ('单据追溯', ('单据概况',)),
)
ORDER_WIDE = ('单据概况','完整参数与技术资料','当时新品清单')
SCOPES = ('决策总览', '数量形成过程', *(s for _, group in SCOPE_GROUPS for s in group))
PRODUCT_FIELDS = (('name','商品名称',178,'text'),('signed','签发数',58,'number'),
                  ('sku','商品编码',130,'text'),('reason','核心理由',132,'text'))


class AuditDialog(QDialog):
    def __init__(self, parent, host, head, products=None, sku='', *, workspace=None):
        super().__init__(parent)
        self.host, self.head, self.workspace = host, head, workspace
        self.disposed = False
        self.loaded_key = None
        self.filtering = False
        self.setObjectName('evidenceWindow')
        self.setStyleSheet(STYLE)
        self.setWindowTitle('当时的补货依据 · 只读')
        if workspace is None:
            fit_window(self,1200,770)
        self.reader = HistoryReader(host.work_repository.path,host.history_reader.cache,self)
        self.pref = getattr(QApplication.instance(),'reading_settings',{}).setdefault('order_trace_workbench',{})
        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.setInterval(350)
        self.save_timer.timeout.connect(self.save_preferences)
        outer = compact_layout(self)
        outer.setContentsMargins(0 if workspace else 10, 0 if workspace else 10,0 if workspace else 10,0 if workspace else 9)
        if workspace is None:
            outer.addWidget(plain((head.get('name') or head.get('store_name') or head['store'])+
                                  ' · '+str(head.get('warehouse') or ''),'traceTitle'))
            outer.addWidget(plain(head['day']+'  ·  '+head['number']+f"  ·  签发 V{head.get('child_revision',head['revision']):03d} · 只读",'muted'))
        self.scope = QComboBox(self)
        self.scope.addItems(SCOPES)
        self.scope.hide()
        # The exact code is shared with the outer order and supports direct links.
        self.sku = QLineEdit(sku,self)
        self.sku.hide()
        self.sku.returnPressed.connect(self.load)
        self.left,self.product_model = QWidget(),RecordModel(PRODUCT_FIELDS,self)
        finder = compact_layout(self.left)
        self.product_search = searchbox('商品名称／编码，空格分词')
        finder.addWidget(self.product_search)
        self.problem = dropdown(tuple((key,text) for _,items in GROUPS for key,text in items))
        self.problem.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.problem.setMinimumContentsLength(7)
        finder.addWidget(self.problem)
        self.products = RecordTable(self.product_model,self.pref.setdefault('evidence_products',{}),self.queue_save,self.left)
        self.products.fields(('name','signed'))
        from joined_history import records
        self.joined=records('evidence',self,finder,self.products,PRODUCT_FIELDS,self.filter_products)
        finder.addWidget(self.products,1)
        self.product_count = Brief()
        finder.addWidget(self.product_count)
        self.product_search.textChanged.connect(self.filter_products)
        self.problem.currentIndexChanged.connect(self.filter_products)
        self.products.selectionModel().currentRowChanged.connect(self.select_product)
        content = QWidget()
        right = compact_layout(content)
        self.title = plain('请选择商品','consoleHeading')
        self.version = plain('', 'consoleNote')
        self.version.setWordWrap(False)
        row0 = row()
        row0.addWidget(self.title,1)
        row0.addWidget(self.version)
        right.addLayout(row0)
        tools = row()
        self.layers = {}
        for heading, key in (('决策总览','决策总览'),('数量形成过程','数量形成过程'),('当时参数','当时参数')):
            b = tool(heading,check=True)
            b.clicked.connect(lambda checked=False,scope=key:self.select_scope(scope))
            self.layers[key] = b
            tools.addWidget(b)
        self.evidence_menu = tool('原始计算证据')
        self.evidence_menu.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(self.evidence_menu)
        self.evidence_menu.setMenu(menu)
        for title, options in SCOPE_GROUPS:
            group = menu.addMenu(title) if len(options)>1 else menu
            for item in options:
                group.addAction(item,lambda checked=False,scope=item:self.select_scope(scope))
        menu.addSeparator()
        menu.addAction('原始附件', self.sources)
        tools.addWidget(self.evidence_menu)
        tools.addStretch(1)
        self.load_btn = tool('重新读取')
        self.load_btn.clicked.connect(self.reload)
        tools.addWidget(self.load_btn)
        right.addLayout(tools)
        self.note = Brief()
        right.addWidget(self.note)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(5)
        self.bar.setRange(0,0)
        self.bar.hide()
        right.addWidget(self.bar)
        self.stack = QStackedWidget()
        right.addWidget(self.stack,1)
        summary = QWidget()
        box = compact_layout(summary)
        band,self.summary_values = value_band(('原模型建议','候选数量','最终签发','签发货值'))
        box.addWidget(band)
        self.reason = plain('—','consoleHeading')
        box.addWidget(self.reason)
        self.adjustment = plain('', 'muted')
        box.addWidget(self.adjustment)
        self.summary_blocks = {}
        for name in ('当时的需求与库存','补货资格核对','约束及人工干预'):
            group, layout = panel(name)
            box.addWidget(group)
            self.summary_blocks[name] = layout
        self.threshold = Threshold()
        self.summary_blocks['补货资格核对'].addWidget(self.threshold)
        box.addStretch(1)
        self.stack.addWidget(scroll_pane(summary))
        self.fields = QWidget()
        data = compact_layout(self.fields)
        self.chart = QuantityBars()
        self.chart.hide()
        data.addWidget(self.chart)
        self.node = plain('', 'muted')
        self.node.hide()
        data.addWidget(self.node)
        self.search = searchbox('搜索当前依据的字段和取值')
        self.parameter_group = dropdown((
            ('','全部参数'),('需求','需求预测'),('趋势','趋势及销量权重'),('仓期','仓周期'),
            ('库存','库存与在途'),('资格','资格与准入'),('保底','保底与箱规'),('例外','预算、例外及首铺'),
        ))
        self.parameter_group.hide()
        self.parameter_group.currentIndexChanged.connect(self.filter_fields)
        filters = row()
        filters.addWidget(self.search,1)
        filters.addWidget(self.parameter_group)
        data.addLayout(filters)
        self.table,self.model = grid(self.fields,['项目','当时值','单位','用途／变化说明'])
        self.table.setObjectName('traceEvidenceFields')
        self.table.setProperty('wrap_business_rows',True)
        from joined_filter_ui import business_grid
        self.joined_fields = business_grid('trace.basis',self.fields,data,self.table,'当时依据 · 只读',
                                           refresh=self.filter_fields)
        data.addWidget(self.table,1)
        self.stack.addWidget(self.fields)
        self.search.textChanged.connect(self.filter_fields)
        self.table.selectionModel().currentRowChanged.connect(self.explain_node)
        self.export_hint = Brief()
        right.addWidget(self.export_hint)
        self.export_btn = button('导出当前补货依据',self.export,True)
        self.export_btn.setEnabled(False)
        self.original_btn = button('商品资料原表',lambda:self.host.export_archive(self.head,'original'))
        self.original_btn.setEnabled(not head.get('deleted'))
        footer = row(button('原始附件',self.sources),None,self.original_btn,self.export_btn)
        if workspace is None:
            footer.addWidget(button('关闭',self.reject))
        right.addLayout(footer)
        self.sections = Sections(self,'evidence',content,left=self.left,sizes=[275,785])
        collapse = self.sections.controls()[0]
        collapse.setText('商品定位')
        tools.insertWidget(0,collapse)
        outer.addWidget(self.sections,1)
        self.scope.currentIndexChanged.connect(self.load)
        self.search_shortcut = QShortcut(QKeySequence('Ctrl+F'),self)
        self.search_shortcut.activated.connect(self.product_search.setFocus)
        if products is None or (products and not isinstance(products[0],dict)):
            self.reader.request({'kind':'detail','head':head},lambda view:self.set_products(view['trace'],sku),self.failed)
        else:
            self.set_products(products,sku)

    def queue_save(self):
        self.save_timer.start()

    def save_preferences(self):
        try:
            display_settings.save()
        except OSError:
            pass

    def set_products(self, rows, sku):
        if self.disposed:
            return
        self.filtering = True
        self.product_model.replace(rows)
        self.filtering = False
        if sku and not any(p['sku']==sku for p in rows):
            self.product_search.setText(sku)
            sku = ''
        self.sku.setText(sku)
        self.filter_products()
        if not self.sku.text() and self.product_model.rowCount():
            self.sku.setText(self.product_model.record(self.product_model.index(0,0))['sku'])
        self.load()

    def filter_products(self,*_):
        if self.filtering:
            return
        self.filtering = True
        group = self.problem.currentData()
        terms = self.product_search.text().casefold().split()
        matches=[i for i,p in enumerate(self.product_model.rows)
                 if group in p['flags'] and all(t in self.product_model.search[i] for t in terms)]
        self.product_model.show_indices(self.joined.indices(matches))
        choose_product(self.products,self.product_model,self.sku.text())
        self.product_count.update_text(f'找到 {self.product_model.rowCount():,} / {len(self.product_model.rows):,} 款')
        self.filtering = False

    def select_product(self,index,*_):
        if self.filtering:
            return
        p = self.product_model.record(index)
        if not p or p['sku']==self.sku.text():
            return
        self.locate(p['sku'],scope='决策总览' if self.scope.currentText() in ORDER_WIDE else None)

    def locate(self, sku, scope=None, reveal=False):
        if not sku:
            return
        self.sku.setText(sku)
        self.filtering = True
        found = choose_product(self.products,self.product_model,sku)
        if not found and reveal:
            self.product_search.clear()
            self.problem.setCurrentIndex(0)
        self.filtering = False
        if not found and reveal:
            self.filter_products()
        if self.workspace is not None:
            self.workspace.sku = sku
        if scope and scope!=self.scope.currentText():
            self.select_scope(scope)
        elif self.loaded_key!=(self.scope.currentText(),sku):
            self.load()

    def select_scope(self, scope):
        if self.scope.currentText()==scope:
            self.load()
        else:
            self.scope.setCurrentText(scope)

    def reload(self):
        if self.loaded_key:
            self.reader.cancel()
        self.load()

    def load(self):
        if self.disposed:
            return
        scope, sku = self.scope.currentText(), self.sku.text().strip()
        for name,b in self.layers.items():
            b.setChecked(scope==name)
        self.evidence_menu.setText(scope if scope not in self.layers else '原始计算证据')
        self.version.setText(f"V{self.head.get('child_revision',self.head['revision']):03d} · 只读")
        self.loaded_key = None
        self.export_btn.setEnabled(False)
        self.load_btn.setEnabled(False)
        self.model.replace([])
        self.stack.setCurrentWidget(self.fields)
        self.chart.set_stages([])
        self.parameter_group.setVisible(scope=='当时参数')
        self.node.setVisible(scope=='数量形成过程')
        self.node.setText('')
        self.bar.show()
        self.note.update_text('正在读取所选签发版本的依据…')
        self.export_hint.update_text(f'{scope} · 完整字段'+(f' · 商品 {sku}' if scope not in ORDER_WIDE else ''))
        if scope not in ORDER_WIDE and not any(p['sku']==sku for p in self.product_model.rows):
            self.failed('请选择本单商品')
            return
        self.reader.request({'kind':'trace_evidence','head':self.head,'scope':scope,'sku':sku},
                            lambda value:self.ready(value,(scope,sku)),self.failed)

    def ready(self, value, key):
        if self.disposed:
            return
        scope, sku = key
        self.loaded_key = key
        rows = value['rows']
        p = value.get('product')
        if p:
            self.set_summary(value)
        else:
            selected = next((row for row in self.product_model.rows if row['sku']==sku),None)
            self.title.setText(selected['name'] or sku if selected else scope)
        if scope=='数量形成过程':
            self.chart.set_stages(value.get('stages',()))
            rows = rows + value.get('supplement',[])
            self.node.setText('所列节点来自当时快照。中间值缺失时可查完整字段。')
        self.model.replace(rows + value.get('extra',[]))
        saved = getattr(QApplication.instance(),'reading_settings',{}).get('tables',{})
        self.table.reading_controller.apply()
        if not saved.get(self.table.reading_controller.key):
            self.table.setColumnWidth(0,180)
            self.table.setColumnWidth(1,155)
            self.table.setColumnWidth(2,68)
        if p and scope=='决策总览':
            self.stack.setCurrentIndex(0)
        self.filter_fields()
        self.bar.hide()
        self.load_btn.setEnabled(True)
        self.export_btn.setEnabled(bool(value['rows']) and scope!='当时商品资料快照' and not self.head.get('deleted'))

    def set_summary(self, value):
        p = value['product']
        self.title.setText(p['name'] or p['sku'])
        self.title.setToolTip('商品编码 '+p['sku'])
        self.version.setText(self.version.text()+' · '+(value.get('version') or '模型版本未留存'))
        for name,(key,kind) in zip(self.summary_values,(('model','number'),('candidate','number'),('signed','number'),('amount','money'))):
            amount = p[key]
            unit = ' '+p['unit'] if kind=='number' and p['unit'] and amount is not None else ''
            self.summary_values[name].setText(show_value(amount,kind)+unit)
        self.reason.setText('核心决策理由  '+p['reason'])
        difference = show_value(p['delta'],'delta')
        self.adjustment.setText(' · '.join(filter(None,(p['type'],
                                f'签发前调整 {difference}' if p['delta'] is not None else '', p['adjustment']))))
        for layout,fields in zip(self.summary_blocks.values(),(value['inputs'],value['qualification'],value['constraints'])):
            previous = layout.itemAt(1)
            if previous is not None and isinstance(previous.widget(), ResponsiveGrid):
                layout.takeAt(1).widget().deleteLater()
            values = []
            for title, amount, unit, help_text in fields:
                tile = QWidget()
                facts = compact_layout(tile)
                facts.setSpacing(2)
                facts.addWidget(plain(str(title),'consoleNote'))
                control = plain(str(amount)+(' '+unit if unit and amount not in ('历史未留存此项','—') else ''))
                control.setToolTip(str(help_text))
                facts.addWidget(control)
                values.append(tile)
            if values:
                layout.insertWidget(1,ResponsiveGrid(values,3,143))
        self.threshold.set_values(p['turnover'],p['threshold'])

    def explain_node(self,index,*_):
        if self.scope.currentText()!='数量形成过程' or not index.isValid():
            return
        data = self.model.rows[self.model.indices[index.row()]]
        self.node.setText(str(data[0])+' · '+str(data[3]))

    def filter_fields(self,*_):
        from business_presenter import title
        self.model.filter(' '.join(title(t) for t in self.search.text().split()))
        key = self.parameter_group.currentData()
        if key and self.scope.currentText()=='当时参数':
            words = {
                '需求':('泊松','库存公式','概率','安全库存','销量'), '趋势':('趋势','权重'),
                '仓期':('备货','到货','所属仓'), '库存':('在途','库存','额度'),
                '资格':('资格','周转','低销','售价','准入'), '保底':('最低','最小','箱规','恢复','保底'),
                '例外':('例外','开关','预算','新品','必卖','活动'),
            }[key]
            self.model.beginResetModel()
            self.model.indices = [i for i in self.model.indices if any(word in self.model.rows[i][0] for word in words)]
            self.model.endResetModel()
        if self.loaded_key:
            self.note.update_text(f'{self.loaded_key[0]} · {len(self.model.rows):,} 项留存依据')

    def failed(self,message):
        if not self.disposed:
            self.loaded_key = None
            self.bar.hide()
            self.load_btn.setEnabled(True)
            self.export_btn.setEnabled(False)
            self.note.update_text('未能读取依据 · '+message)

    def export(self):
        key = (self.scope.currentText(),self.sku.text().strip())
        if self.loaded_key!=key or not self.export_btn.isEnabled():
            return
        scope,sku=key
        name=self.head['number']+f'-V{self.head["revision"]:03d}-'+scope+('' if scope in ORDER_WIDE else '-'+sku)+'.xlsx'
        path,_=export_locations.save_file(self,'导出当前范围的完整依据',name,'Excel (*.xlsx)')
        if path:
            self.export_btn.setEnabled(False)
            self.bar.show()
            self.note.update_text('正在导出所选历史版本…')
            self.reader.request({'kind':'form_export','head':self.head,'scope':scope,'sku':sku,'path':path,
                                 'business_view':True},self.exported,self.failed)

    def exported(self,path):
        from business_presenter import file_name
        if not self.disposed:
            self.bar.hide()
            self.export_btn.setEnabled(True)
            self.note.update_text('已保存 '+file_name(path))
            self.note.setToolTip(path)

    def sources(self):
        self.reader.request({'kind':'attachments','head':self.head},self.show_sources,self.failed)

    def show_sources(self,rows):
        if self.disposed:
            return
        from pathlib import Path
        from business_presenter import file_name
        from readable_ui import technical
        d=QDialog(self)
        d.setWindowTitle('当时的原文件')
        fit_window(d,1000,560)
        layout=QVBoxLayout(d)
        table,model=grid(d,['资料类型／仓','原文件名','留存状态'],[[r[0],file_name(r[1]),r[3]] for r in rows])
        layout.addWidget(table,1)
        toggle,body=technical(d,'','查看文件位置及校验值')
        layout.addWidget(toggle);layout.addWidget(body)
        def selection(index):
            item=rows[model.indices[index.row()]]
            body.setPlainText('原位置 '+str(item[1])+'\nSHA-256 '+str(item[2]))
        table.clicked.connect(selection)
        note=Brief()
        layout.addWidget(note)
        def save():
            i=table.currentIndex().row()
            if i<0:
                return
            item=rows[model.indices[i]]
            if item[3]!='已留存':
                note.update_text('历史原文件未留存')
                return
            path,_=export_locations.save_file(d,'保存原文件副本',Path(item[1]).name,'原文件 (*)')
            if path:
                self.reader.request({'kind':'source_export','head':self.head,'sha':item[2],'path':path},
                                    lambda p:note.update_text('已保存 '+p),note.update_text)
        download=button('下载选中的原文件',save)
        download.setEnabled(not self.head.get('deleted'))
        layout.addLayout(row(None,download,button('关闭',d.accept)))
        d.exec()
        self.reader.cancel()
        self.load()

    def dispose(self):
        self.disposed=True
        self.reader.shutdown()
        if self.save_timer.isActive():
            self.save_timer.stop()
            self.save_preferences()

    def done(self,code):
        self.dispose()
        super().done(code)
