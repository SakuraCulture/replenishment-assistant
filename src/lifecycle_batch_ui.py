"""One continuous workspace for file recognition, association and atomic save."""
from pathlib import Path
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QHBoxLayout,QStackedWidget,QWidget,
    QTableWidget,QTableWidgetItem,QComboBox,QFileDialog,QMessageBox,QPushButton,QCompleter,QCheckBox,QLineEdit,QPlainTextEdit)
from ui_controls import button,label
from business_ui import run
from runtime_support import Cancelled
import lifecycle_batch as batch
import lifecycle_io as io
import order_lifecycle as service
import lifecycle_diagnostics as diagnostics


class BatchImport(QDialog):
    def __init__(self,parent,host,stage=None,scope=None,*,guided=False):
        super().__init__(parent);self.host=host;self.stage=stage;self.scope=scope
        self.paths=[];self.documents=[];self.issues=[];self.excluded=[];self.heads=[];self.receipt=None;self.review=None;self.busy=False
        self.payment_index=None;self.read_ready=False;self.files=[];self.targets=[]
        self.guided = guided
        self.checking_sources = False
        self.refresh_demand = False
        self.setObjectName('lifecycleBatchImport');self.setWindowTitle('批量导入单据');self.resize(1240,820);self.setAcceptDrops(True)
        title = io.TITLES.get(stage, '生命周期单据')
        target = f'所选 {len(scope)} 张仓单' if scope is not None else '按文件关联原仓单'
        root=QVBoxLayout(self);self.identity=label(f'{title} · {target}','section');root.addWidget(self.identity)
        if scope is not None:self.identity.setToolTip('\n'.join(h['number'] for h in scope))
        hint = {
            'payment': '按原单身份识别付款资料。存在多张候选时，请按实际付款选择原单。',
            'operations': '导入整张运营签发单，核对数量、原仓单及修订影响后保存。',
            'return': '导入整张门店回传单，核对原签发版本及业务差异后保存。',
            'receipt': '导入整张实际收货单，按原采购及实际收货范围核对。',
        }.get(stage, '可同批拖入不同环节的单据。系统按原仓单识别范围，并按上下游顺序核对。')
        root.addWidget(label(hint,'muted'))
        self.pages=QStackedWidget();root.addWidget(self.pages,1);queue=QWidget();v=QVBoxLayout(queue);self.pages.addWidget(queue)
        row=QHBoxLayout();row.addWidget(button('选择文件',self.choose));row.addWidget(button('重新读取全部文件',self.reload))
        from lifecycle_ui import template
        for s in io.ALL_STAGES:row.addWidget(button('下载'+io.TITLES[s]+'模板',lambda checked=False,k=s:template(self,k)))
        v.addLayout(row)
        row = QHBoxLayout()
        self.file_note = label('')
        self.file_note.setObjectName('batchImportFileCounts')
        self.file_note.setWordWrap(False)
        self.file_note.setToolTip('按文件计数。文件的所有已识别来源单均关联后，计入已关联。')
        row.addWidget(self.file_note, 1)
        self.file_detail_btn = button('查看文件识别详情', self.file_details)
        self.file_detail_btn.setEnabled(False)
        row.addWidget(self.file_detail_btn)
        v.addLayout(row)
        self.update_match_summary()
        self.match_bar=QWidget();match_layout=QVBoxLayout(self.match_bar);match_layout.setContentsMargins(0,0,0,0)
        row=QHBoxLayout();row.addWidget(label('店铺名称可独立维护，也可不配置；认单后在下一页核对数量和金额。'))
        self.source_company=QComboBox();self.source_company.addItem('自动识别（无需选择来源企业）',None)
        self.match_mode=QComboBox()
        for title,value in [('首次付款优先','first'),('重复导入 / 付款更正优先','correction'),('全部有效生命周期','all')]:self.match_mode.addItem(title,value)
        row.addWidget(self.match_mode);self.remember_matching=QCheckBox('保存本次认单对应');self.remember_matching.setChecked(True);row.addWidget(self.remember_matching)
        self.match_more=QCheckBox('更多候选筛选');row.addWidget(self.match_more);row.addWidget(button('聚水潭店铺名称维护',self.maintain_shop_names));match_layout.addLayout(row)
        self.match_filters=QWidget();filters_layout=QVBoxLayout(self.match_filters);filters_layout.setContentsMargins(0,0,0,0)
        row=QHBoxLayout();row.addWidget(label('指定来源企业（仅需要时设置）'));row.addWidget(self.source_company,1);filters_layout.addLayout(row)
        row=QHBoxLayout();self.match_from=QLineEdit();self.match_from.setPlaceholderText('候选起始日 YYYY-MM-DD，选填');self.match_to=QLineEdit();self.match_to.setPlaceholderText('候选结束日 YYYY-MM-DD，选填');row.addWidget(self.match_from);row.addWidget(self.match_to)
        row.addWidget(button('筛选候选日期',self.filter_candidates));row.addWidget(button('扩大到全部日期',self.expand_candidates));row.addWidget(button('刷新索引并重新识别',self.refresh_payment_index));row.addWidget(button('维护已确认门店对应',self.maintain_aliases));filters_layout.addLayout(row)
        self.match_filters.hide();self.match_more.toggled.connect(self.match_filters.setVisible);match_layout.addWidget(self.match_filters)
        filters_layout.addWidget(label('指定企业时，本批文件须来自该企业。自动模式支持同店两仓混合；不猜测或回写企业身份。日期只筛候选显示。','muted'));self.match_bar.hide();v.addWidget(self.match_bar)
        self.source_company.currentIndexChanged.connect(self.rematch);self.match_mode.currentIndexChanged.connect(self.rematch)
        self.table=QTableWidget(0,7);self.table.setHorizontalHeaderLabels(['纳入','来源文件 / 来源订单','环节','商品行数','补货单号（整单关联）','读取范围','识别状态与下一步']);self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        for i,w in enumerate([50,270,130,85,380,260]):self.table.setColumnWidth(i,w)
        from joined_filter_ui import readonly_table, table_titles
        from joined_filter import Field
        self.joined_files=readonly_table('orders.import.sources',queue,v,self.table,table_titles(self.table),
                  skip=(0,4),mapping={3:Field('lines','商品行数','number')},
                  scope='仅定位来源 · 核对全部已纳入的来源（含筛选外）')
        v.addWidget(self.table,1)
        self.selection_note=QPlainTextEdit('选择一行查看完整来源、目标签发单及识别原因。');self.selection_note.setReadOnly(True)
        self.selection_note.setMinimumHeight(76);self.selection_note.setMaximumHeight(130);v.addWidget(self.selection_note)
        self.table.currentCellChanged.connect(lambda *_:self.describe_selection())
        row=QHBoxLayout();row.addWidget(button('划分选中来源组并绑定签发单',self.split_selected));row.addWidget(button('查看识别依据与候选',self.explain_binding));row.addWidget(button('查看文件关联信息',self.file_identity));v.addLayout(row)
        self.table.setColumnWidth(6,420)
        self.issue_table=QTableWidget(0,4,self);self.issue_table.setHorizontalHeaderLabels(['问题文件 / 原因','环节','修正映射','本次不纳入']);self.issue_table.setColumnWidth(0,495);self.issue_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers);self.issue_table.hide()
        self.note=label('同单同环节有多份文件时只能选择一份。','muted')
        self.note.setFixedHeight(36)
        self.note.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        v.addWidget(self.note)
        row=QHBoxLayout();row.addWidget(button('取消',self.reject));row.addWidget(button('恢复上次保存并继续',self.recover_save));self.preview_btn=button('核对并准备保存',self.preview,True);row.addWidget(self.preview_btn);v.addLayout(row)
        self.source_tick=QTimer(self)
        self.source_tick.setSingleShot(True)
        self.source_tick.timeout.connect(self.source_count)
        self.table.itemChanged.connect(lambda it:self.source_tick.start(0) if self.joined_files.plan and it.column()==0 else None)
        self.joined_files.changed.connect(self.source_count)
        from table_readability import fit_window,install
        fit_window(self,1240,820)
        for table in (self.table,self.issue_table):install(table)
        self.table.reading_controller.apply()
        # Cell widgets may shrink with columns; never paint over the reason.
        for i,w in enumerate([50,240,105,75,340,90,390]):self.table.setColumnWidth(i,w)

    def source_count(self,item=None):
        if self.checking_sources:
            self.preview_btn.setText('正在核对，完成后显示预览')
            return
        if self.refresh_demand:
            self.preview_btn.setText('刷新原仓单并核对')
            return
        if item is not None and hasattr(item,'column') and item.column()!=0:return
        if not self.joined_files.plan:
            self.preview_btn.setText('核对并准备保存')
            return
        chosen=[i for i in range(self.table.rowCount()) if self.table.item(i,0) and
                self.table.item(i,0).checkState()==Qt.CheckState.Checked]
        outside=sum(self.table.isRowHidden(i) for i in chosen)
        self.preview_btn.setText(f'核对全部已纳入 {len(chosen)} 项（含筛选外 {outside} 项）')

    def choose(self):
        paths,_=QFileDialog.getOpenFileNames(self,'选择完整单据（可跨订单、跨环节）','','Excel (*.xlsx)')
        if paths:self.add_paths(paths)
    def dragEnterEvent(self,event):
        urls=event.mimeData().urls()
        if not self.busy and urls and all(u.isLocalFile() and Path(u.toLocalFile()).suffix.lower()=='.xlsx' for u in urls):event.acceptProposedAction()
    def dropEvent(self,event):
        if not self.busy:self.add_paths([u.toLocalFile() for u in event.mimeData().urls()]);event.acceptProposedAction()
    def add_paths(self,paths):
        if self.busy:
            return
        if self.pages.currentIndex()!=0:
            QMessageBox.information(self,'请先返回文件范围','预览已固定，先返回再加入文件。');return
        self.paths=list(dict.fromkeys([*self.paths,*[str(Path(p).resolve()) for p in paths]]));self.reload()
    def reload(self):
        if not self.paths or self.busy:return
        self.busy=True;self.read_ready=False;self.preview_btn.setEnabled(False)
        self.documents=[];self.issues=[];self.heads=[];self.payment_index=None;self.targets=[];self.table.setRowCount(0);self.issue_table.setRowCount(0)
        self.files = []
        self.file_detail_btn.setEnabled(False)
        self.update_match_summary()
        try:
            from lifecycle_file_reads import read_for
            data=run(self,read_for,(self.host.work_repository.path,self.paths,self.stage),'读取并识别生命周期文件')
            self.documents, self.issues, self.files = data['documents'], data['issues'], data['files']
            self.excluded=[]
            self.file_detail_btn.setEnabled(bool(self.files))
            paid=any(d['scan']['stage']=='payment' and d['scan']['rows'][0].get('adapter')=='paid_order' for d in self.documents)
            self.match_bar.setVisible(paid)
            if paid:
                from payment_matching import build_identification
                self.payment_index=run(self,build_identification,(self.host.work_repository.path,self.scope),'读取当前签发身份和付款对应')
                self.heads=self.scope if self.scope is not None else self.payment_index['heads']
                self.populate_sources()
                self.identify_payments()
            else:
                self.payment_index=None;self.heads=self.numbered_targets(self.documents)
            self.populate()
            self.read_ready=True;self.preview_btn.setEnabled(True)
        except Cancelled:self.note.setText('读取已取消，未保存任何单据。可重新读取。')
        except Exception as exc:self.note.setText('读取未完成：'+str(exc))
        finally:self.busy=False
        if (self.guided and self.read_ready and not self.issues and self.documents
                and all(self.chosen_target(combo) for combo in self.targets)):
            from lifecycle_duplicates import find
            if not any(find(d['scan']['rows']) for d in self.documents):
                QTimer.singleShot(0, self.preview_identified)

    def preview_identified(self):
        if self.isVisible() and self.pages.currentIndex() == 0 and not self.busy and not self.refresh_demand:
            self.preview()

    def numbered_targets(self,documents):
        return self.scope if self.scope is not None else run(self,batch.import_targets,(self.host.work_repository.path,documents),'读取可关联订单')
    def populate(self):
        self.table.setRowCount(len(self.documents));self.targets=[]
        for i,d in enumerate(self.documents):
            rows=d['scan']['rows'];r=rows[0];source=r.get('source_order',{});check=QTableWidgetItem();check.setFlags(Qt.ItemFlag.ItemIsEnabled|Qt.ItemFlag.ItemIsUserCheckable);check.setCheckState(Qt.CheckState.Checked if d.get('selected',True) else Qt.CheckState.Unchecked);self.table.setItem(i,0,check)
            title=r['source']['file']+(' / '+str(source.get('店铺名称') or '原表未提供店名')+' / '+str(source.get('内部订单号')) if source else ' / '+str(r.get('signed_number') or r.get('document_number') or '缺单号'))
            for j,text in ((1,title),(2,io.TITLES[d['scan']['stage']]),(3,str(len(rows))),(5,'、'.join(dict.fromkeys(x['source']['sheet'] for x in rows)))):self.table.setItem(i,j,QTableWidgetItem(text))
            combo=QComboBox();combo.setMinimumWidth(0);combo.setMinimumContentsLength(12);combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            explanation=diagnostics.binding(d,self.heads,scoped=self.scope is not None);choices=explanation['candidates']
            automatic_head=choices[0] if choices and explanation['automatic'] else None
            if d.get('payment_match') is not None and (self.match_from.text().strip() or self.match_to.text().strip()):
                start,end=self.match_from.text().strip(),self.match_to.text().strip()
                choices=[h for h in choices if (not start or h['day']>=start) and (not end or h['day']<=end)]
                preserve=d.get('target') or automatic_head
                if preserve and not any(h['number']==preserve['number'] for h in choices):choices=[preserve,*choices]
            prompt='尚未自动对应订单'
            if explanation.get('name_context'):
                prompt=f'店仓已识别，请选原单（{len(choices)} 张）' if choices else '店仓已识别，当前范围无可选仓单'
            combo.setProperty('identifiedStore',bool(explanation.get('name_context')))
            combo.addItem(prompt,None)
            for h in choices:
                status='已确认付款' if h.get('payment_version') is not None else '尚未确认付款'
                amount=(h.get('features') or {}).get('amount')
                summary=f' · 分配金额 {amount} 元' if amount is not None else ''
                combo.addItem(f"{h['day']} · {h.get('name',h['store'])} ({h['store']}) · {h['warehouse']} · {h['number']} · V{h['revision']:03d} · {status}{summary}",h)
            combo.setEditable(True);combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert);combo.completer().setFilterMode(Qt.MatchFlag.MatchContains);combo.completer().setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
            if automatic_head:combo.setCurrentIndex(next((n+1 for n,h in enumerate(choices) if h['number']==automatic_head['number']),0))
            if d.get('target'):
                index=next((n+1 for n,h in enumerate(choices) if h['number']==d['target']['number']),0);combo.setCurrentIndex(index)
            self.table.setCellWidget(i,4,combo);self.targets.append(combo)
            combo.currentTextChanged.connect(self.describe_selection)
            combo.currentTextChanged.connect(self.update_match_summary)
            cell=QTableWidgetItem(explanation['state']+'：'+explanation['reason']);cell.setToolTip(cell.text());self.table.setItem(i,6,cell)
        self.issue_table.setRowCount(len(self.issues))
        for i,issue in enumerate(self.issues):
            cell=QTableWidgetItem(str(issue.get('path') or issue['info']['name'])+'：'+diagnostics.issue(issue['message'])+'\n'+issue['message']);cell.setToolTip(cell.text());self.issue_table.setItem(i,0,cell)
            c=QComboBox()
            for s in io.ALL_STAGES:c.addItem(io.TITLES[s],s)
            c.setCurrentIndex(io.ALL_STAGES.index(issue.get('stage') or 'return'));self.issue_table.setCellWidget(i,1,c)
            b=button('修正字段映射',lambda checked=False,n=i:self.map_issue(n));b.setEnabled('info' in issue);self.issue_table.setCellWidget(i,2,b)
            self.issue_table.setCellWidget(i,3,button('本次不读取未识别部分',lambda checked=False,n=i:self.exclude_issue(n)))
        if self.issue_table.parentWidget() is not self:
            self.issue_table.setVisible(bool(self.issues))
        self.table.verticalHeader().setDefaultSectionSize(68);self.issue_table.verticalHeader().setDefaultSectionSize(72)
        if self.documents and self.table.currentRow()<0:self.table.setCurrentCell(0,1)
        self.joined_files.refresh_rows()
        self.source_count()
        self.describe_selection()
        self.update_match_summary()

    @staticmethod
    def chosen_target(combo):
        return combo.currentData() if combo.currentText()==combo.itemText(combo.currentIndex()) else None

    def update_match_summary(self):
        states = {}
        for document, combo in zip(self.documents, self.targets):
            for file in document['scan']['files']:
                path = file['path']
                states[path] = states.get(path, True) and self.chosen_target(combo) is not None
        matched = sum(states.values())
        problems = {issue.get('path') or issue['info']['path'] for issue in self.issues}
        self.file_note.setText(f'已读 {len(self.files)} 份 · 已关联 {matched} 份 · 待关联 {len(states)-matched} 份 · 文件问题 {len(problems)} 份')

        if self.payment_index and self.targets and not problems:
            missing = [c for c in self.targets if not self.chosen_target(c)]
            named = sum(bool(c.property('identifiedStore')) for c in missing)
            note = f'已对应订单 {len(self.targets)-len(missing)} 份'
            if missing:
                note += f' · 待选原单 {len(missing)} 份'
                if named:
                    note += f'，其中 {named} 份已识别店仓'
                note += '。请按业务日期和仓单号选择原单。'
            else:
                note += '。请核对金额和商品后再保存。'
            self.note.setText(note)

    def file_details(self):
        if not self.files:
            return
        from business_ui import grid
        from table_readability import fit_window
        dialog = QDialog(self)
        dialog.setWindowTitle('文件和工作表识别详情')
        fit_window(dialog, 1080, 660)
        layout = QVBoxLayout(dialog)
        outcomes = {}
        for i, (document, combo) in enumerate(zip(self.documents, self.targets)):
            text = self.chosen_target(combo)
            reason = text['number'] if text else self.table.item(i, 6).text()
            for file in document['scan']['files']:
                for sheet in dict.fromkeys(row['source']['sheet'] for row in document['scan']['rows']):
                    outcomes.setdefault((file['path'], sheet), []).append(reason)
        rows = []
        for file in self.files:
            parts = [(sheet, io.TITLES[stage]) for stage, sheet in file['sheets']]
            parts.extend((sheet, '未明确识别') for sheet in file.get('unidentified', ()))
            for sheet, stage in parts or [('', '')]:
                reason = '、'.join(dict.fromkeys(outcomes.get((file['path'], sheet), ())))
                rows.append([file['name'], sheet, stage, reason or file['status'], file['path']])
        table, _ = grid(dialog, ['来源文件', '工作表', '识别环节', '关联单号或待核原因', '完整路径'], rows)
        for col, width in enumerate((280, 155, 125, 340, 440)):
            table.setColumnWidth(col, width)
        layout.addWidget(table, 3)
        layout.addWidget(self.issue_table, 2)
        self.issue_table.setVisible(bool(self.issues))
        layout.addWidget(button('返回批量导入', dialog.accept))
        try:
            dialog.exec()
        finally:
            self.issue_table.setParent(self)
            self.issue_table.hide()

    def describe_selection(self):
        i=self.table.currentRow()
        if i<0 or i>=len(self.documents) or i>=len(getattr(self,'targets',[])):
            self.selection_note.clear()
            return
        source=self.table.item(i,1);status=self.table.item(i,6);target=self.chosen_target(self.targets[i])
        text=('来源：'+source.text() if source else '')+'\n目标签发：'+(f"{target['day']} · {target.get('name',target['store'])} ({target['store']}) · {target['warehouse']} · {target['number']}" if target else '尚未确认')
        if status:text+='\n'+status.text()
        self.selection_note.setPlainText(text)
    def explain_binding(self):
        index=self.table.currentRow()
        if index<0 or index>=len(self.documents):self.note.setText('请先选择一个来源订单。');return
        result=diagnostics.binding(self.documents[index],self.heads,scoped=self.scope is not None)
        from readable_ui import details
        rows=[]
        for h in result['candidates']:rows.append([h['day'],h['store'],h.get('name',''),h['warehouse'],h['number'],f"V{h['revision']:03d}",(result.get('candidate_reasons') or {}).get(h['number'],'已有来源单号对应' if result['state']=='已识别原内部单号' else '候选；下一步完整核对数量和金额')])
        for item in result['rejected']:
            h=item['head'];rows.append([h['day'],h['store'],h.get('name',''),h['warehouse'],h['number'],f"V{h['revision']:03d}",item['reason']])
        trace='；'.join(str(k)+' '+str(v) for k,v in result.get('trace',[]))
        details(self,'识别依据与原单候选',['业务日期','门店编码','门店名称','仓','补货单号','签发修订','匹配依据 / 排除原因'],rows,result['state']+'：'+result['reason']+('\n'+trace if trace else ''))

    def identify_payments(self):
        if not self.payment_index:return
        from payment_matching import identify_documents
        source_scope,mode=self.source_company.currentData(),self.match_mode.currentData()
        args=self.host.work_repository.path,self.documents,self.payment_index,self.scope,source_scope,mode
        values=run(self,identify_documents,args,'按来源、生命周期、时间及明细识别付款仓单')
        for d,result in zip(self.documents,values):
            if result is not None:d['payment_match']=result

    def populate_sources(self):
        previous=self.source_company.currentData();self.source_company.blockSignals(True)
        try:
            self.source_company.clear();self.source_company.addItem('自动识别（无需选择来源企业）',None)
            for source in self.payment_index['accounts']['choices']:self.source_company.addItem(source['name']+' · '+' / '.join(source['warehouses']),source['coid'])
            self.source_company.setCurrentIndex(next((i for i in range(self.source_company.count()) if self.source_company.itemData(i)==previous),0))
        finally:self.source_company.blockSignals(False)

    def maintain_aliases(self):
        if self.busy:return
        from payment_matching_ui import maintain_aliases
        if maintain_aliases(self,self.host.work_repository.path):self.refresh_payment_index()

    def maintain_shop_names(self):
        if self.busy or getattr(self.host,'closing',False):return
        from payment_shop_names_ui import open_names
        open_names(self,self.host)
        if not getattr(self.host,'closing',False):self.refresh_payment_index()

    def rematch(self,*_):
        if self.busy or not self.payment_index:return
        self.capture();self.busy=True
        try:
            for d in self.documents:
                if d.get('payment_match') is not None:d['target']=None
            self.identify_payments();self.populate();self.read_ready=True;self.preview_btn.setEnabled(True)
        except Cancelled:self.read_ready=False;self.preview_btn.setEnabled(False);self.note.setText('识别已取消，未保存付款或对应关系；请重新识别后核对')
        except Exception as exc:self.read_ready=False;self.preview_btn.setEnabled(False);self.note.setText('识别未完成：'+str(exc))
        finally:self.busy=False

    def filter_candidates(self):
        if not self.read_ready:return
        try:
            from datetime import date
            for value in (self.match_from.text().strip(),self.match_to.text().strip()):
                if value:date.fromisoformat(value)
            if self.match_from.text().strip() and self.match_to.text().strip() and self.match_from.text().strip()>self.match_to.text().strip():raise ValueError('起始日不能晚于结束日')
            self.capture();self.populate()
        except ValueError as exc:self.note.setText('候选日期无效：'+str(exc))

    def expand_candidates(self):
        if not self.read_ready:return
        self.capture();self.match_from.clear();self.match_to.clear();self.populate()

    def refresh_payment_index(self):
        if self.busy or not self.payment_index:return
        self.capture();self.busy=True
        try:
            from payment_matching import build_identification
            self.payment_index=run(self,build_identification,(self.host.work_repository.path,self.scope),'刷新当前签发身份和付款对应')
            self.populate_sources()
            for d in self.documents:
                if d.get('payment_match') is not None:d['target']=None
            self.heads=self.scope if self.scope is not None else self.payment_index['heads'];self.identify_payments();self.populate();self.read_ready=True;self.preview_btn.setEnabled(True)
        except Cancelled:self.read_ready=False;self.preview_btn.setEnabled(False);self.note.setText('索引刷新已取消，未保存付款；请刷新后继续')
        except Exception as exc:self.read_ready=False;self.preview_btn.setEnabled(False);self.note.setText('刷新未完成：'+str(exc))
        finally:self.busy=False
    def file_identity(self):
        index=self.table.currentRow()
        if index>=0 and index<len(self.documents):path=self.documents[index]['scan']['files'][0]['path']
        else:
            path,_=QFileDialog.getOpenFileName(self,'只读查看文件关联信息','','Excel (*.xlsx)')
        if not path:return
        try:
            info=run(self,io.inspect,([path],),'只读核对文件关联信息')[0]
            rows=[[e['sheet'],e['number'],e['store'],e['warehouse'] or '未分仓',e['day'],f"V{e['revision']:03d}",e['created']] for e in info.get('identity',[])]
            note='隐藏关联页完整，导入时仍须与当前资料目录中的原签发核对。' if rows else '没有系统关联页。文件属性：'+str({k:v for k,v in info.get('properties',{}).items() if k in ('补货单号','修订')})+'；缺少明确身份时，需要人工核对完整原单。'
            from readable_ui import details
            details(self,'文件关联信息（只读）',['业务工作表','补货单号','门店编码','仓','业务日期','签发修订','签发保存时间'],rows,note)
        except Cancelled:pass
        except Exception as exc:
            from readable_ui import failure
            failure(self,'文件关联信息未通过',exc)
    def split_selected(self):
        i=self.table.currentRow()
        if i<0 or i>=len(self.documents):self.note.setText('请先选择需要划分的来源组。');return
        self.capture();document=self.documents[i];rows=document['scan']['rows'];d=QDialog(self);d.setWindowTitle('选择记录范围与目标签发单');d.resize(1000,600);v=QVBoxLayout(d)
        v.addWidget(label('勾选属于同一完整订单的记录，再选择签发单。余下记录保留待绑定；不按商品、时间或行位置猜归属。','muted'))
        table=QTableWidget(len(rows),6);table.setHorizontalHeaderLabels(['纳入该订单','原表 / 行','商品编码','商品名称','本环节数量','门店 / 仓']);table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers);v.addWidget(table,1)
        for n,r in enumerate(rows):
            item=QTableWidgetItem();item.setFlags(Qt.ItemFlag.ItemIsEnabled|Qt.ItemFlag.ItemIsUserCheckable);item.setCheckState(Qt.CheckState.Unchecked);table.setItem(n,0,item)
            for j,value in enumerate([r['source']['sheet']+' / '+str(r['source']['row']),r['sku'],r['name'],r['quantity'],r.get('store','')+' / '+r.get('warehouse','')],1):table.setItem(n,j,QTableWidgetItem('空白' if value is None else str(value)))
        target=QComboBox();target.addItem('请选择签发单',None)
        for h in self.heads:target.addItem(f"{h['day']} · {h.get('name',h['store'])} · {h['warehouse']} · {h['number']}",h)
        target.setEditable(True);target.setInsertPolicy(QComboBox.InsertPolicy.NoInsert);target.completer().setFilterMode(Qt.MatchFlag.MatchContains);v.addWidget(target)
        row=QHBoxLayout();row.addWidget(button('取消',d.reject));row.addWidget(button('划分并绑定选中记录',d.accept,True));v.addLayout(row)
        if d.exec()!=QDialog.DialogCode.Accepted:return
        try:
            if not target.currentData():raise ValueError('请选择明确的签发单')
            parts=batch.split_document(document,[n for n in range(len(rows)) if table.item(n,0).checkState()==Qt.CheckState.Checked],target.currentData())
            self.documents[i:i+1]=parts;self.populate()
        except Exception as exc:self.note.setText('未划分：'+str(exc))
    def capture(self):
        for i,d in enumerate(self.documents):
            combo=self.targets[i];d['selected']=self.table.item(i,0).checkState()==Qt.CheckState.Checked
            d['target']=self.chosen_target(combo)
    def exclude_issue(self,index):
        self.capture();self.excluded.append(self.issues.pop(index));self.populate()
        self.note.setText('已明确排除未识别部分；其余已识别工作表仍在上方，是否纳入由勾选决定。重新读取可恢复排除项。')
    def map_issue(self,index):
        from lifecycle_ui import Mapping
        issue=self.issues[index];stage=self.issue_table.cellWidget(index,1).currentData();m=Mapping(self,self.host.work_repository.path,stage,issue['info'])
        if m.exec()!=QDialog.DialogCode.Accepted:return
        try:
            scan=run(self,io.scan,(stage,m.specs()),'校验映射后的完整单据');self.capture();sha=issue['info']['sha']
            documents=[d for d in self.documents if d['scan']['files'][0]['sha']!=sha]+batch.group_scan(scan)
            if self.payment_index is None:self.heads=self.numbered_targets(documents)
            self.documents=documents
            self.issues.pop(index);self.populate()
        except Exception as exc:self.note.setText('映射未通过：'+str(exc))
    def preview(self):
        if self.busy:return
        if not self.read_ready:self.problem('尚未进入核对页','文件读取或识别尚未完成，请重新读取后再核对；未保存任何单据。');return
        if self.issues:self.problem('尚未进入核对页','请打开“查看文件识别详情”，处理问题文件，或明确选择本次不纳入。');return
        self.capture();self.busy=True
        self.checking_sources=True
        self.preview_btn.setEnabled(False)
        self.source_count()
        try:
            # Keep the scanned originals intact. A decision belongs only to this
            # preview and must be made again when returning to the file range.
            import lifecycle_duplicates
            from lifecycle_duplicate_ui import resolve_document
            documents=[]
            for document in self.documents:
                if document.get('selected',True) and lifecycle_duplicates.find(document['scan']['rows']):
                    resolved=resolve_document(self,document)
                    if resolved is None:
                        self.note.setText('已取消重复商品处理，尚未保存；原文件和读取范围保留。')
                        return
                    documents.append(resolved)
                else:documents.append(document)
            if self.refresh_demand:
                documents=run(self,batch.refresh_selected_demand,(self.host.work_repository.path,documents),
                              '刷新原仓单的回传与运营依据')
            from lifecycle_import_workflow import prepare, review_scope
            title = ('按完整付款单核对并冻结识别对应' if self.payment_index
                     else '按整单和上下游顺序核对')
            self.plan = run(
                self, prepare,
                (self.host.work_repository.path, documents, self.scope, self.payment_index,
                 self.source_company.currentData(), self.remember_matching.isChecked()),
                title,
            )
            from lifecycle_ui import Review
            if self.review:self.pages.removeWidget(self.review);self.review.deleteLater()
            self.review=Review(self,self.plan);self.review.setWindowFlags(Qt.WindowType.Widget);self.review.save.clicked.disconnect();self.review.save.clicked.connect(self.save)
            if self.plan.get('payment_matching'):
                scope=self.source_company.currentData();name=self.source_company.currentText()
                self.review.layout().insertWidget(0,label(('本批指定付款来源：'+name if scope else '本批按文件证据自动认单，不修改企业身份及门店资料。')+'；'+('确认保存时同时保留本次认单对应，供重复导入和金额更正使用。' if self.remember_matching.isChecked() else '本次不新增认单对应关系。'),'muted'))
            total, pending, omitted = review_scope(self.plan, self.documents, self.excluded)
            self.review.layout().insertWidget(0,label(f"本批拟保存 {total} 份；仅留存待核 {pending} 份；未纳入 {len(omitted)} 项。"+('\n未纳入：'+'；'.join(omitted) if omitted else ''),'section'))
            from operations_rework import show_review
            show_review(self, self.review, self.plan)
            from payment_correction import present
            present(self, self.review, self.plan.get('payment_effects'), self.host)
            for b in self.review.findChildren(QPushButton):
                if b.text()=='取消':b.setText('返回文件范围');b.clicked.disconnect();b.clicked.connect(lambda:self.pages.setCurrentIndex(0))
            self.pages.addWidget(self.review);self.pages.setCurrentWidget(self.review)
        except Cancelled:self.note.setText('预览已取消，未保存。')
        except Exception as exc:self.problem('尚未进入核对页',str(exc))
        finally:
            self.busy=False
            self.checking_sources=False
            self.preview_btn.setEnabled(self.read_ready)
            self.source_count()
    def problem(self,title,reason):
        if self.stage in ('return','operations') and any(s in reason for s in (
                '单据在预览后被更新','上游单据在预览后变化','回传或运营签发已更新')):
            self.refresh_demand=True
            self.preview_btn.setText('刷新原仓单并核对')
            reason=reason.removesuffix('，请重新核对').removesuffix('，请刷新并重新核对本仓单。')
            reason+='。已保留原文件。点击「刷新原仓单并核对」比较最新数量，本次不会自动保存。'
        self.pages.setCurrentIndex(0);self.note.setText(title+'：'+(reason if len(reason)<=220 else reason[:220]+'…完整原因见上方说明或弹窗详情。'))
        # The worker reports the actual failing document. The current selection
        # can be another order and is never evidence about the failure source.
        detail=title+'\n'+reason
        self.selection_note.setPlainText(detail)
        if getattr(self,'parallel_workflow',False) and (not self.isVisible() or not self.isActiveWindow()):
            return
        box=QMessageBox(self);box.setIcon(QMessageBox.Icon.Warning);box.setWindowTitle(title)
        box.setText('本次核对未完成，尚未保存单据。' if title=='尚未进入核对页' else '保存未完成，请核对单据历史和以下原因后再重试。')
        box.setInformativeText(reason if len(reason)<=420 else reason[:420]+'…\n完整原因可展开详细信息查看。')
        box.setDetailedText(detail);box.setStandardButtons(QMessageBox.StandardButton.Ok);box.exec()
    def save(self):
        if self.busy or not self.plan['plans']:return
        from lifecycle_ui import commit
        try:
            self.busy=True;self.receipt=commit(self,self.host,self.plan)
            self.pages.setCurrentIndex(0);self.preview_btn.setEnabled(False);self.table.setEnabled(False)
            self.note.setText(f'核对完成，共处理 {len(self.receipt)} 份单据。')
            self.accept()
        except Cancelled:self.pages.setCurrentIndex(0);self.note.setText('已安全取消，未保存；可重新核对。')
        except Exception as exc:self.problem('保存未完成',str(exc))
        finally:self.busy=False
    def recover_save(self):
        if self.busy:return
        from lifecycle_recovery_ui import show
        receipt=show(self,self.host,self.scope,self.stage)
        if receipt:self.receipt=receipt;self.accept()
    def reject(self):
        if not self.busy:super().reject()
        elif getattr(self,'parallel_workflow',False):self.hide()


def import_batch(parent,host,stage=None,scope=None,paths=None,*,guided=False,on_saved=None):
    center = getattr(host,'production_tasks',None)
    if center and on_saved is not None:
        from order_keys import execution_reference
        key = ('lifecycle-import',stage,tuple(execution_reference(h) for h in scope or ()))
        def reopen():
            return center.show_view(key, create)
        def create():
            d=BatchImport(host,host,stage,scope,guided=guided)
            d.parallel_workflow = True
            d.task_scope = f'{len(scope)} 张仓单' if scope is not None else '按文件原单关联'
            d.task_resources = ('files',)
            d.return_task = reopen
            d.finished.connect(lambda _:on_saved(d.receipt) if d.receipt else None)
            return d
        dialog = reopen()
        if paths:
            QTimer.singleShot(0,dialog,lambda:dialog.add_paths(paths))
        return dialog
    dialog=BatchImport(parent,host,stage,scope,guided=guided)
    if paths:
        QTimer.singleShot(0,lambda:dialog.add_paths(paths))
    dialog.exec();result=dialog.receipt;dialog.deleteLater()
    if result and on_saved is not None:on_saved(result)
    return result
