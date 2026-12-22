"""Grouped whole-document import, history and export; fixed mirror naming."""
import export_locations
from pathlib import Path
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QDialog, QVBoxLayout, QHBoxLayout, QFormLayout, QComboBox, QLineEdit, QFileDialog, QMessageBox, QListWidget, QScrollArea, QWidget, QInputDialog, QGroupBox, QCheckBox, QPlainTextEdit, QStackedWidget
from ui_controls import button, label
from business_ui import run, grid, Task
from interaction_ui import confirm, review_rows
from import_ui import ImportDialog
from runtime_support import Cancelled
import lifecycle_io as io
import order_lifecycle as service

def warn(parent, exc):
    if not isinstance(exc, Cancelled): QMessageBox.warning(parent, '未完成', str(exc))

def template(parent, stage):
    path, _ = export_locations.save_file(parent, '下载' + io.TITLES[stage] + '最低标准模板', io.TITLES[stage] + '模板.xlsx', 'Excel (*.xlsx)')
    if path:
        try: io.template(stage, path if path.lower().endswith('.xlsx') else path+'.xlsx'); QMessageBox.information(parent, '模板已保存', path)
        except Exception as exc: warn(parent, exc)

class Files(ImportDialog):
    def __init__(self, parent, stage):
        QDialog.__init__(self, parent); self.stage = stage; self.multiple = stage!='payment'; self.paths = []; self.extensions = ('.xlsx',); self.setAcceptDrops(True); self.resize(780,380); self.setWindowTitle('导入'+io.TITLES[stage]+' · 1/3 选择文件')
        v = QVBoxLayout(self); v.addWidget(label('拖入所选仓单的一份完整付款表，沿用原表数量和商品金额。' if stage=='payment' else '拖入完整单据；门店回传可直接使用修改数量后的签发单。每店每仓独立保存。', 'section')); self.list = QListWidget(); v.addWidget(self.list)
        row = QHBoxLayout(); row.addWidget(button('选择文件', self.choose)); row.addWidget(button('下载'+io.TITLES[stage]+'模板', lambda: template(self,stage))); v.addLayout(row)
        v.addWidget(label('数量空白、缺行在核对确认后按0；未导入整单不是0。付款不记录付款时间，数量不乘箱规。', 'muted'))
        row = QHBoxLayout(); self.go = button('读取并校验', self.accept, True); self.go.setEnabled(False); row.addWidget(self.go); row.addWidget(button('取消', self.reject)); v.addLayout(row)

class Mapping(QDialog):
    def __init__(self,parent,path,stage,info):
        super().__init__(parent); self.path=path; self.stage=stage; self.info=info; self.setWindowTitle('导入'+io.TITLES[stage]+' · 2/3 字段映射'); self.resize(940,760); v=QVBoxLayout(self)
        v.addWidget(label(info['name'],'section')); top=QHBoxLayout(); self.sheet=QComboBox(); self.sheet.addItems([s['sheet'] for s in info['sheets']]); top.addWidget(label('工作表')); top.addWidget(self.sheet)
        self.profiles=service.mappings(path,stage); self.profile=QComboBox(); self.profile.addItems(['选择映射方案',*self.profiles]); top.addWidget(self.profile); top.addWidget(button('应用映射方案',self.apply_profile)); top.addWidget(button('另存映射方案',self.save_profile)); v.addLayout(top)
        self.same_headers=QCheckBox('同时读取本文件表头完全相同的工作表');self.same_headers.setChecked(True);v.addWidget(self.same_headers);self.sheet_scope=label('','muted');v.addWidget(self.sheet_scope);self.same_headers.toggled.connect(self.describe_scope)
        v.addWidget(label('只提供本环节数量；上环节数量和差额由系统读取。按补货单号关联，单张订单详情可自动带入。修订、门店、仓库、单位由系统维护。','muted'))
        scroll=QScrollArea(); scroll.setWidgetResizable(True); body=QWidget(); form=QFormLayout(body); self.fields={}; self.defaults={}
        for f in io.input_fields(stage):
            row=QHBoxLayout(); combo=QComboBox(); self.fields[f]=combo; row.addWidget(combo,1)
            if f in ('门店编码','供货仓','数量单位','币种'):
                e=QLineEdit(); e.setPlaceholderText('未映射时使用此明确固定值'); self.defaults[f]=e; row.addWidget(e)
                if f=='数量单位': e.setText('库存单位')
            form.addRow(f+('（可空；随后选择签发单）' if f=='补货单号' else '（必填）' if f in io.required(stage) else '（选填）'),row)
        scroll.setWidget(body); v.addWidget(scroll,1); self.sample,self.sample_model=grid(self,[]); self.sample.setMaximumHeight(130); v.addWidget(self.sample)
        row=QHBoxLayout(); row.addWidget(button('下一步：核对整单',self.accept,True)); row.addWidget(button('取消',self.reject)); v.addLayout(row); self.sheet.currentIndexChanged.connect(self.populate); self.populate()
    def populate(self):
        s=self.info['sheets'][self.sheet.currentIndex()]; self.headers=s['headers']
        self.compat_mapping=io.auto_mapping(self.stage,self.headers)
        self.compat_defaults={'数量单位':'库存单位'}
        for f,c in self.fields.items():
            c.clear(); c.addItem('不读取',None)
            for i,h in enumerate(self.headers): c.addItem(f'{i+1}列 · {h if h is not None else "（空表头）"}',i)
            index=self.compat_mapping.get(f)
            if index is not None:c.setCurrentIndex(index+1)
        self.sample_model.headers=[str(h) for h in self.headers]; self.sample_model.replace([list(r[:len(self.headers)])+[None]*max(0,len(self.headers)-len(r)) for r in s['sample']])
        self.describe_scope()
    def spec(self):
        return {**{k:self.info[k] for k in ('path','sha','name','properties')},'sheet':self.sheet.currentText(),'headers':self.headers,'mapping':{**self.compat_mapping,**{f:c.currentData() for f,c in self.fields.items()}},'defaults':{**self.compat_defaults,**{f:e.text().strip() for f,e in self.defaults.items() if e.text().strip()}},'order_number_only':True}
    def specs(self):
        selected=self.spec()
        return [{**selected,'sheet':s['sheet']} for s in self.info['sheets'] if s['headers']==self.headers] if self.same_headers.isChecked() else [selected]
    def describe_scope(self):
        if not hasattr(self,'headers'):return
        chosen=[s['sheet'] for s in self.info['sheets'] if s['headers']==self.headers] if self.same_headers.isChecked() else [self.sheet.currentText()]
        skipped=[s['sheet'] for s in self.info['sheets'] if s['sheet'] not in chosen]
        self.sheet_scope.setText('本次读取：'+'、'.join(chosen)+('；不读取：'+'、'.join(skipped) if skipped else ''))
    def apply_profile(self):
        p=self.profiles.get(self.profile.currentText())
        if not p:return
        if p['headers']!=self.headers: QMessageBox.warning(self,'表头不匹配','已保存的表头/列序不同，请重新映射。'); return
        self.compat_mapping.update({k:v for k,v in p['mapping'].items() if k not in self.fields})
        self.compat_defaults.update(p.get('defaults',{}))
        for f,c in self.fields.items(): c.setCurrentIndex(c.findData(p['mapping'].get(f)))
        for f,e in self.defaults.items(): e.setText(p.get('defaults',{}).get(f,''))
    def save_profile(self):
        name,ok=QInputDialog.getText(self,'保存字段映射','方案名称（只保存映射，不保存业务文件）')
        if not ok or not name.strip():return
        name=name.strip()
        if name in self.profiles and not confirm(self,'覆盖映射方案',name+' 已存在，是否覆盖？'):return
        try:
            s=self.spec(); self.profiles=run(self,service.mappings,(self.path,self.stage,name,{k:s[k] for k in ('headers','mapping','defaults')}),'保存映射方案',False); self.profile.clear(); self.profile.addItems(['选择映射方案',*self.profiles]); self.profile.setCurrentText(name)
        except Exception as exc:warn(self,exc)

def head_text(h): return f"{h['day']} · {h.get('name',h['store'])}（{h['store']}）· {h['warehouse']} · {h['number']}"+('（历史记录）' if h['revision']!=h['current_revision'] else '')

class Bindings(QDialog):
    def __init__(self,parent,scan,heads,scope=None):
        super().__init__(parent); self.bindings={}; self.combos={}; self.setWindowTitle('导入'+io.TITLES[scan['stage']]+' · 3/3 绑定整单'); self.resize(1100,650); v=QVBoxLayout(self)
        v.addWidget(label('每组完整单据只关联一张店仓单的一个签发修订。未提供修订时必须手动选择。','section')); scroll=QScrollArea(); scroll.setWidgetResizable(True); body=QWidget(); form=QVBoxLayout(body)
        groups={}
        for r in scan['rows']: groups.setdefault(service.binding_key(r),[]).append(r)
        for k,rows in groups.items():
            r=rows[0]; candidates=service.matching(r,heads)
            if scope: candidates=[h for h in candidates if service.key(h)==service.key(scope)]
            form.addWidget(label(f"源单 {r['document_number'] or r['signed_number'] or '未提供单号'} · {r['store'] or '未填门店'} · {r['warehouse'] or '未填仓'} · {len(rows)}行")); c=QComboBox(); c.addItem('请选择确切店仓单及签发修订',None)
            for h in candidates:c.addItem(head_text(h),h)
            if len(candidates)==1 and ((r['signed_number'] and r['revision']) or scope): c.setCurrentIndex(1)
            self.combos[k]=c; form.addWidget(c)
            if not candidates: form.addWidget(label('无符合条件的签发单；请核对单号、门店、仓与修订。不能跨仓或猜测关联。','muted'))
        scroll.setWidget(body); v.addWidget(scroll,1); row=QHBoxLayout(); cancel=button('取消',self.reject); cancel.setDefault(True); row.addWidget(cancel); self.go=button('预览完整单据差异',self.accept,True); row.addWidget(self.go); v.addLayout(row)
        for c in self.combos.values():c.currentIndexChanged.connect(self.update)
        self.update()
    def update(self):
        self.bindings={k:c.currentData() for k,c in self.combos.items()}; self.go.setEnabled(all(self.bindings.values()))

class Review(QDialog):
    def __init__(self,parent,plan,*,show_source_notices=True):
        super().__init__(parent); self.setObjectName('lifecycleReview'); self.setWindowTitle('确认保存完整单据'); self.resize(1200,740); v=QVBoxLayout(self); summary=[]; rows=[]; orders={}; self.stages=io.ALL_STAGES if any(p['stage']=='operations' for p in plan['plans']) else io.STAGES
        stats = []
        has_unknown = False
        from aoxiang_payment_preflight import payment_row_status
        for p in plan['plans']:
            h=p['head'];payload=p['payload'];basis=payload['basis'];origins=[r['quantity_origin'] for r in payload['rows']]
            origins = p.get('review_origins', origins)
            outside = p.get('review_extra', payload['extra'])
            is_payment = p['stage'] == 'payment'
            omitted_payment = {r['sku'] for r in payload['rows'] if is_payment and r['quantity_origin'] == 'missing'}
            blank_payment = {r['sku'] for r in payload['rows'] if is_payment and r['quantity_origin'] == 'blank'}
            unknown = bool(blank_payment) or any(r['base_quantity'] is None and r['sku'] not in omitted_payment for r in payload['rows'])
            has_unknown |= unknown
            blank, missing = ('空白待核', '缺行待核') if unknown else ('空白转0', '缺行转0')
            if is_payment:
                missing = '本次付款单未列'
            status = ('数量待核，仅留存' if unknown else '上游未就绪，仅留存待核' if payload['pending'] else '可核对')
            if is_payment:
                payment_problem, explanation = payment_row_status(p)
                status = explanation if payment_problem else '实付明细可用于采购'
            basis_text='签发建议' if basis['stage']=='signed' else io.TITLES[basis['stage']]
            summary.append(head_text(h)+' · '+io.TITLES[p['stage']]+(' · 更新已有单据' if p['expected'] else ' · 新增单据')+f"\n依据：{basis_text}；系统自动读取上环节数量；{len(payload['rows'])}款；明确0 {origins.count('zero')}款、{blank} {origins.count('blank')}款、{missing} {origins.count('missing')}款；清单外 {len(outside)}款；同值重复 {p['duplicates']}行"+(f'；{status}' if payload['pending'] or is_payment else '')+('；本次明确确认整单为0，不生成原始Excel。' if payload['explicit_zero'] else ''))
            stats.append([h['number'],io.TITLES[p['stage']],len(payload['rows']),origins.count('zero'),origins.count('blank'),origins.count('missing'),len(outside),p['duplicates'],status])
            source=next((r['source_order'] for r in payload['raw_rows'] if r.get('source_order')),None)
            resolved=sum(bool(r.get('duplicate_resolution')) for r in payload['raw_rows'])
            if resolved:summary.append(f'本次明确选择了 {resolved} 款重复商品的原始行；未采用行不累加，保存后可在单据版本中查看采用记录。')
            if p.get('source_evidence'):summary.append('业务内容与当前版本相同；仅留存本次新原件，不新增业务版本，不使下游依据失效。')
            if source:summary.append('来源店铺：'+str(source.get('店铺名称'))+'；内部订单：'+str(source.get('内部订单号'))+'；线上订单：'+str(source.get('线上订单号'))+'。请与上方所选店仓单核对。')
            if show_source_notices and payload.get('payment_source',{}).get('type')=='jst_import_return':
                v.addWidget(label(h['number']+'：使用聚水潭导入单作为付款来源；内部号可在“订单详情 → 维护聚水潭内部订单号”补填。确认前请核实外部导入无异常且已经付款。','section'))
            for row in p['differences']:
                values = [*row, io.TITLES[p['stage']]]
                if row[2] in omitted_payment:
                    values[7] = '本次付款单未列出'
                elif row[2] in blank_payment:
                    values[5:8] = [None, None, '数量待核']
                rows.append(values)
            item=orders.setdefault(h['number'],[h['number'],*['本次未提供']*len(self.stages)])
            needs_review = payment_problem == 'PAYMENT_PENDING' if is_payment else payload['pending']
            item[1+self.stages.index(p['stage'])]=('内容相同' if not p['changed'] else '拟更新' if p['expected'] else '拟新增')+(' · 仅留存待核' if needs_review else '')
        self.overview,self.overview_model=grid(self,['补货单号',*[io.TITLES[s] for s in self.stages]],list(orders.values()))
        self.overview.setMaximumHeight(min(150,36+len(orders)*32));v.addWidget(self.overview)
        disclosure=QCheckBox('查看完整读取范围与0 / 空白 / 缺行统计');v.addWidget(disclosure)
        details=QPlainTextEdit();details.setReadOnly(True);details.setPlainText('\n'.join(summary));details.setMaximumHeight(150);details.hide();v.addWidget(details);disclosure.toggled.connect(details.setVisible)
        self.stats,self.stats_model=grid(self,['补货单号','环节','商品款数','明确0','空白','缺行','清单外','重复行','状态'],stats);self.stats.setMaximumHeight(150);v.addWidget(self.stats)
        self.stats.clicked.connect(self.select_stat)
        self.search=QLineEdit();self.search.setPlaceholderText('搜索单号 / 商品编码 / 名称 / 处理说明');self.category=QComboBox();self.category.addItems(['全部','数量变化','明确填0','空白按0','缺行按0','清单外商品','本次付款单未列出'])
        if has_unknown:
            self.category.addItem('数量待核')
        self.stage_filter=QComboBox();self.stage_filter.addItems(['全部环节',*[io.TITLES[s] for s in self.stages]]);filters=QHBoxLayout();filters.addWidget(self.stage_filter);filters.addWidget(self.category);filters.addWidget(self.search);v.addLayout(filters)
        from review_paging import review_grid
        self.all_rows=rows;self.table,self.model=review_grid(self,['补货单号','环节','商品编码','商品名称','上环节数量（自动）','本环节数量','差额（自动）','处理说明','上次保存数量（自动）','源单商品金额'],self.display_rows(rows));v.addWidget(self.table,1);self.category.currentTextChanged.connect(self.filter_rows);self.stage_filter.currentTextChanged.connect(self.filter_rows);self.search.textChanged.connect(self.filter_rows);self.overview.clicked.connect(self.select_order)
        self.table.setColumnWidth(1,120)
        corrections=[ [p['head']['number'],*r] for p in plan['plans'] for r in p.get('calibration',[]) ];correction_table=None
        if corrections:
            v.addWidget(label('与上次保存的差异（校准后保留原件和旧值；不修改仓占用或收货事实）','section'))
            correction_table,correction_model=review_grid(self,['补货单号','商品编码','名称','原数量','新数量','原金额','新金额','原外部单号','新外部单号'],corrections)
            correction_table.setMaximumHeight(180);v.addWidget(correction_table)
        confirmation = '我已核对完整读取范围。待核数量随原件留存，核实后可重新导入。' if has_unknown else '我已核对完整读取范围；对照范围内空白/缺行按0，不累计旧版本。'
        has_payment = any(p['stage']=='payment' for p in plan['plans'])
        if has_payment and not has_unknown:
            confirmation = '我已核对完整读取范围及实际付款商品、数量和金额。'
        if (has_unknown or has_payment) and any(p['stage']=='return' for p in plan['plans']):
            confirmation += ' 门店回传的空白数量和缺行按0保存。'
        self.complete=QCheckBox(confirmation+(' 此表确为已付款商品明细，商品金额即实付。' if has_payment else ''));v.addWidget(self.complete)
        self.extra_ack=QCheckBox('清单外商品已逐项核对，确属所选门店和仓单；完全匹配不上时已重新核对订单。');self.extra_ack.setVisible(any(p.get('review_extra', p['payload']['extra']) for p in plan['plans']));self.extra_ack.setChecked(not any(p.get('review_extra', p['payload']['extra']) for p in plan['plans']));v.addWidget(self.extra_ack)
        v.addWidget(label('数量与推荐不同不阻止环节完成。确认后独立留存新版本和原件，不修改签发、计算或其它环节。','muted'))
        row=QHBoxLayout(); cancel=button('取消',self.reject); cancel.setDefault(True); row.addWidget(cancel); self.save=button('确认保存完整单据',self.accept,True); self.save.setEnabled(False); self.save.setAutoDefault(False);self.complete.toggled.connect(self.allow_save);self.extra_ack.toggled.connect(self.allow_save);row.addWidget(self.save);v.addLayout(row)
        from lifecycle_review_layout import arrange
        arrange(self,plan,details,disclosure,filters,row,correction_table)
    def select_stat(self,index):
        self.scope_tree.setCurrentItem(self.scope_tree.topLevelItem(0))
        row=self.stats_model.rows[self.stats_model.indices[index.row()]];self.search.setText(row[0]);self.stage_filter.setCurrentText(row[1])
        category = {3:'明确填0',4:'空白按0',5:'缺行按0',6:'清单外商品'}.get(index.column(),'全部')
        if index.column() == 5 and row[1] == io.TITLES['payment']:
            category = '本次付款单未列出'
        if index.column() == 4 and '数量待核' in row[-1]:
            category = '数量待核'
        self.category.setCurrentText(category)
    def allow_save(self):self.save.setEnabled(self.complete.isChecked() and self.extra_ack.isChecked())
    @staticmethod
    def display_rows(rows):
        from fulfillment_layout import quantity
        display = []
        for number, _, sku, name, upstream, current, difference, note, saved, amount, stage in rows:
            amounts = [quantity(value) if value is not None else None for value in
                       (upstream, current, difference, saved, amount)]
            display.append([number, stage, sku, name, *amounts[:3], note, *amounts[3:]])
        return display
    def select_order(self,index):
        self.scope_tree.setCurrentItem(self.scope_tree.topLevelItem(0))
        self.search.setText(self.overview_model.rows[index.row()][0])
        self.stage_filter.setCurrentText(io.TITLES[self.stages[index.column()-1]] if index.column() else '全部环节')
    def filter_rows(self):
        from decimal import Decimal
        kind = self.category.currentText()
        stage = self.stage_filter.currentText() if self.stage_filter.currentIndex() else None
        numbers = getattr(self, 'scope_numbers', None)
        scope = None if numbers is None else set(numbers)

        def matches(row):
            if scope is not None and row[0] not in scope:
                return False
            if stage is not None and row[-1] != stage:
                return False
            if kind == '数量变化':
                return row[6] is not None and Decimal(str(row[6])) != 0
            return kind == '全部' or kind in row[7]

        positions = None
        if scope is not None or stage is not None or kind != '全部':
            positions = (i for i, row in enumerate(self.all_rows) if matches(row))
        self.model.select(positions, self.search.text())
        if hasattr(self, 'view_scope'):
            self.view_scope.setText(f'筛选结果 {len(self.model.indices)} / {len(self.all_rows)} 行，确认保存本批全部 {self.review_count} 份。翻页和筛选仅影响查看。')

def commit(parent,host,plan):
    stages={p['stage'] for p in plan.get('plans',())}
    title={frozenset(['return']):'保存门店回传',frozenset(['operations']):'保存运营签发',
           frozenset(['payment']):'保存实际付款'}.get(frozenset(stages),'保存完整单据')
    title+=f" · {len(plan.get('plans',()))} 张"
    if getattr(parent,'parallel_workflow',False):
        if plan.get('plans') and all(p['stage'] == 'payment' for p in plan['plans']):
            plan = dict(plan, continue_purchase=True)
        def saved(result):
            what=('请继续运营签发' if stages=={'return'} else '请继续库存分配' if stages=={'operations'}
                  else '请在原批查看结果')
            return 'COMPLETE',f'已核实保存 {len(result)} 张 · '+what
        return run(parent,service.commit,(host.work_repository.path,plan),title,outcome=saved)
    from work_feedback_ui import checking
    checking(host,title+' · 正在核对仓单及版本')
    task=Task(parent,service.commit,(host.work_repository.path,plan),title)
    def boundary(message):
        if message==service.COMMIT_BOUNDARY:task.cancellable=False;task.cancel_btn.setEnabled(False);task.cancel_btn.setText('正在提交，暂不能取消')
    task.worker.status.connect(boundary); previous=getattr(host,'_large_io_dialog',None);host._large_io_dialog=task
    try:task.worker.start();task.exec();task.worker.wait();result,error=task.result,task.error
    finally:host._large_io_dialog=previous;task.deleteLater()
    if host.closing:QTimer.singleShot(0,host.close)
    if error:raise error
    return result

def import_document(parent,host,stage,head=None):
    from lifecycle_batch_ui import import_batch
    return import_batch(parent,host,stage,[head] if head else None)

def import_group(parent,host,head=None,refresh=lambda:None,scope_provider=None):
    group=QGroupBox('生命周期单据导入'); row=QHBoxLayout(group)
    def action(stage):
        from lifecycle_batch_ui import import_batch
        scope=[head] if head else (scope_provider() or None) if scope_provider else None
        if import_batch(parent,host,stage,scope):refresh()
    row.addWidget(button('批量导入单据（可混合环节）',lambda:action(None),True))
    group.stage_buttons = {}
    for s in io.ALL_STAGES:
        control = button('导入'+io.TITLES[s], lambda checked=False,k=s:action(k))
        row.addWidget(control)
        group.stage_buttons[s] = control
    return group

def review_again(parent,host,head,stage,zero=False):
    try:
        fn=service.zero_plan if zero else service.recheck
        plan=run(parent,fn,(host.work_repository.path,head,stage),'整单为0核对' if zero else '按新上游版本重新核对');d=Review(parent,plan)
        if d.exec()!=QDialog.DialogCode.Accepted:return
        return commit(parent,host,plan)
    except Exception as exc:warn(parent,exc)

def export_selected(parent,host,heads,kind='comparison'):
    if not heads:return
    mode,ok=QInputDialog.getItem(parent,'选择导出方式','仅导出所选完整仓单；不受商品表搜索影响。',['每店每仓每修订一个文件','每仓一表多订单'],0,False)
    if not ok:return
    count=len(heads) if mode.startswith('每店') else len({h['warehouse'] for h in heads})
    if not confirm(parent,'核对导出范围','\n'.join(head_text(h) for h in heads)+f'\n共 {len(heads)} 张仓单，预计 {count} 个文件；'+mode+'。商品搜索不会缩小导出范围。'):return
    folder=export_locations.directory(parent,'选择导出目录（不会覆盖已有文件）')
    if not folder:return
    try:
        result=run(parent,service.export,(host.work_repository.path,heads,folder,kind,'separate' if mode.startswith('每店') else 'combined'),'导出生命周期资料')
        from readable_ui import file_results
        file_results(parent,result['files'],'导出结果',('已取消剩余项。' if result['cancelled'] else '')+('失败：'+result['error'] if result['error'] else ''))
        return result
    except Exception as exc:warn(parent,exc)

class Document(QDialog):
    def __init__(self,parent,host,head,stage):
        super().__init__(parent); self.host=host; self.head=head; self.stage=stage; self.setWindowTitle(io.TITLES[stage]+' · '+head['number']); self.resize(1200,730); v=QVBoxLayout(self)
        v.addWidget(label(head_text(head),'section')); self.versions=QComboBox(); v.addWidget(self.versions); self.table,self.model=grid(self,['商品编码','商品名称','本版数量（库存单位）','源单数量','源单单位','实际金额','币种','外部单号','日期','源表 / 行','备注']); v.addWidget(self.table,1)
        from joined_filter_ui import business_grid
        business_grid('orders.revision',self,v,self.table)
        self.files=QComboBox(); v.addWidget(self.files); row=QHBoxLayout(); row.addWidget(button('下载此版本原文件',self.download)); row.addWidget(button('关闭',self.reject)); v.addLayout(row)
        self.edit_btn=button('新增本环节更正版',self.correct);row.insertWidget(0,self.edit_btn)
        self.correction_note=label('','muted');self.correction_note.setWordWrap(True);v.insertWidget(2,self.correction_note)
        self.changed=False
        self.duplicate_audit=button('查看重复商品采用记录',self.show_duplicate_audit)
        row.insertWidget(0,self.duplicate_audit);self.versions.currentIndexChanged.connect(self.update_duplicate_audit)
        self.versions.currentIndexChanged.connect(self.show_version);self.reload_versions()
    def reload_versions(self):
        from functools import partial
        self.docs=run(self,partial(service.history,mark_effective=True),
                      (self.host.work_repository.path,self.head,self.stage),'读取单据版本')
        self.versions.clear()
        for d in self.docs:
            current=d['effective'] and self.versions.count()==0
            self.versions.addItem(('当前 · ' if current else '历史只读 · ')+f"第{d['version']}版 · {d['saved']}"+(' · 手动更正' if d['payload'].get('manual_correction') else ''),d)
        self.show_version();self.update_duplicate_audit()
    def correct(self):
        from order_amendments_ui import open_editor
        if open_editor(self,self.host,self.head,self.stage):
            self.changed=True;self.reload_versions()
    def update_duplicate_audit(self):
        d=self.versions.currentData()
        self.duplicate_audit.setVisible(bool(d and any(r.get('duplicate_resolution') for r in d['payload'].get('raw_rows',[]))))
    def show_duplicate_audit(self):
        from lifecycle_duplicates import audit_rows
        from readable_ui import details
        d=self.versions.currentData()
        if d:details(self,'重复商品采用记录',['商品编码','采用结果','原文件','工作表','Excel行号','原数量','原单位','原金额','币种'],audit_rows(d['payload'].get('raw_rows',[])),'数量和金额整行采用；未采用行不累加。原始文件仍完整保留，可从单据版本下载。')
    def show_version(self):
        d=self.versions.currentData(); self.files.clear()
        self.edit_btn.setEnabled(bool(d) and d['effective'] and self.versions.currentIndex()==0 and not self.head.get('deleted')
                                 and not (self.head.get('kind')=='material' and self.stage in ('return','operations')))
        audit=d['payload'].get('manual_correction') if d else None
        note=f"经办人 {audit['operator']} · 原版本 {audit['prior']['version']} · {audit['reason']}" if audit else ''
        if d:
            access=('当前版。可下载原文件，保存更正会另存新版本。' if self.edit_btn.isEnabled() else
                    '历史依据 · 只读。可下载此版本原文件。' if not d['effective'] or self.versions.currentIndex()!=0 else
                    '本环节只读。可下载此版本原文件。')
            note=access+(' · '+note if note else '')
        self.correction_note.setText(note)
        self.correction_note.setVisible(bool(note))
        self.model.replace([[r['sku'],r['name'],r['base_quantity'],r['quantity'],r['unit'],r['amount'],r['currency'],r['document_number'],r['document_date'],'；'.join(s['file']+'/'+s['sheet']+':'+str(s['row']) for s in r['sources']), '；'.join(str(x) for x in (r.get('processing_note'),r.get('note')) if x)] for r in d['payload']['rows']] if d else [])
        if d:
            for f in d.get('attachments',d['payload']['files']):self.files.addItem(f['name'],f)
    def download(self):
        f=self.files.currentData();d=self.versions.currentData()
        if not f or not d:return
        target,_=export_locations.save_file(self,'下载原文件',f['name'],'Excel (*.xlsx)')
        if target:
            try:run(self,service.attachment,(self.host.work_repository.path,self.head,self.stage,d['version'],f['sha'],target),'下载单据原件')
            except Exception as exc:warn(self,exc)

class LifecycleDialog(QDialog):
    def __init__(self,parent,host,head,on_audit=None,*,workspace=None):
        super().__init__(parent);self.host=host;self.head=head;self.workspace=workspace
        self.setWindowTitle('订单生命周期 · '+head['number']);self.resize(1400,820);v=QVBoxLayout(self)
        heading=label(head_text(head),'section');v.addWidget(heading)
        self.note=label('');v.addWidget(self.note)
        self.imports=import_group(self,host,head,self.refresh);v.addWidget(self.imports)
        self.import_buttons = self.imports.stage_buttons
        if workspace:
            v.setContentsMargins(0,0,0,0)
            heading.hide()
            self.note.hide()
        self.view_picker = QComboBox()
        self.view_picker.addItems(['商品对照', '按数量查看环节', '按SKU款数查看环节', '按货值查看环节'])
        v.addWidget(self.view_picker)
        self.contents = QStackedWidget(self)
        v.addWidget(self.contents, 1)
        products = QWidget(self.contents)
        product_layout = QVBoxLayout(products)
        product_layout.setContentsMargins(0, 0, 0, 0)
        tools = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText('筛选商品编码／名称／资料说明')
        self.differences = QComboBox()
        self.differences.addItems(['全部商品', '门店减量', '运营增减', '付款数量变化', '收货数量变化', '分配减量'])
        tools.addWidget(self.differences)
        tools.addWidget(self.search, 1)
        product_layout.addLayout(tools)
        self.table, self.model = grid(products, service.HEADERS)
        self.table.setColumnWidth(0, 130)
        from joined_filter_ui import business_grid
        self.comparison_filters=business_grid('orders.comparison',self,product_layout,self.table,'查看本单 · 导出整张仓单',refresh=self.filter_products)
        product_layout.addWidget(self.table, 1)
        self.contents.addWidget(products)
        summary = QWidget(self.contents)
        summary_layout = QVBoxLayout(summary)
        summary_layout.setContentsMargins(0, 0, 0, 0)
        summary_layout.addWidget(label('货值注明原始口径。‘—’表示无可核事实或缺少可比依据。', 'muted'))
        self.summary, self.summary_model = grid(summary, [])
        for column, width in enumerate((106, 92, 142, 112, 94, 86, 85, 255)):
            self.summary.setColumnWidth(column, width)
        summary_layout.addWidget(self.summary, 1)
        self.contents.addWidget(summary)
        self.search.textChanged.connect(self.filter_products)
        self.differences.currentIndexChanged.connect(self.filter_products)
        self.view_picker.currentIndexChanged.connect(self.display_view)
        sources=QGroupBox('单据与依据');row=QHBoxLayout(sources);row.addWidget(button('查看决策依据',on_audit or (lambda:host.open_archive(head))));self.views={}
        for s in io.ALL_STAGES:self.views[s]=button('查看'+io.TITLES[s]+'版本',lambda checked=False,k=s:self.document(k));row.addWidget(self.views[s])
        self.payment_reference_btn=button('维护聚水潭内部订单号',self.payment_references);row.addWidget(self.payment_reference_btn)
        self.jst_manual_btn=button('聚水潭人工处理',self.open_jst_manual)
        row.addWidget(self.jst_manual_btn)
        v.addWidget(sources)
        ax=QGroupBox('翱象采购（以已确认付款为依据）');ax_row=QHBoxLayout(ax);self.ax_purchase=button('翱象采购／人工处理',self.open_ax_purchase);ax_row.addWidget(self.ax_purchase);ax_row.addWidget(label('生成预览、上传建单、核对原任务；建单后保留待提交。','muted'));ax_row.addStretch();v.addWidget(ax)
        self.ax_receipt=button('查看 / 同步翱象收货',self.open_ax_receipt);ax_row.addWidget(self.ax_receipt)
        exports=QGroupBox('数据导出');row=QHBoxLayout(exports);self.export_confirmation=button('导出签发单',lambda:host.export_order(head));row.addWidget(self.export_confirmation);self.exports={}
        for s in io.ALL_STAGES:self.exports[s]=button('导出'+io.TITLES[s],lambda checked=False,k=s:export_selected(self,host,[head],k));row.addWidget(self.exports[s])
        row.addWidget(button('导出生命周期对照',lambda:export_selected(self,host,[head])));v.addWidget(exports)
        corrections=QGroupBox('重新核对（保留原版本）');row=QHBoxLayout(corrections);self.rechecks={}
        self.manual_edit=button('手动更正',self.correct);row.addWidget(self.manual_edit)
        for s in io.ALL_STAGES:self.rechecks[s]=button('重新核对'+io.TITLES[s],lambda checked=False,k=s:self.recheck(k));row.addWidget(self.rechecks[s])
        v.addWidget(corrections);zeros=QGroupBox('特殊情况：明确确认本环节整单为0');row=QHBoxLayout(zeros);self.zeros={}
        for s in io.ALL_STAGES:self.zeros[s]=button('确认'+io.TITLES[s]+'整单为0',lambda checked=False,k=s:self.recheck(k,True));row.addWidget(self.zeros[s])
        v.addWidget(zeros)
        legacy=QGroupBox('历史兼容资料（不计为付款）');row=QHBoxLayout(legacy);row.addWidget(button('查看旧版门店回传',self.legacy_returns));row.addWidget(button('查看旧实际下单资料',self.legacy_purchases));row.addStretch();row.addWidget(button('关闭',self.reject));v.addWidget(legacy)
        self.compact_actions(sources, ax, exports, corrections, zeros, legacy)
        self.refresh()

    def compact_actions(self, sources, purchases, exports, corrections, zeros, legacy):
        from fulfillment_layout import menus, row
        from PySide6.QtWidgets import QPushButton
        if self.workspace:
            from history_trace_lifecycle import LifecycleProducts
            self.trace = LifecycleProducts(self.workspace,self)
            # Expose the same guarded action on the toolbar; keep legacy menu access.
            self.manual_edit.setEnabled(False)
            self.trace.actions.addWidget(self.manual_edit)
            self.trace.set_actions([
                ('导入', self.imports.findChildren(QPushButton)),
                ('单据与依据', [b for b in sources.findChildren(QPushButton)
                             if b not in (self.payment_reference_btn,self.jst_manual_btn)]),
                ('平台处理', [self.payment_reference_btn,self.jst_manual_btn,None,self.ax_purchase,self.ax_receipt]),
                ('导出', exports.findChildren(QPushButton)),
                ('更多处理', [self.manual_edit, *self.rechecks.values(), None] +
                 zeros.findChildren(QPushButton) + [None] +
                 [b for b in legacy.findChildren(QPushButton) if b.toolTip()!='关闭' and b.text()!='关闭']),
            ])
            for hidden in (self.contents,self.view_picker,self.imports,sources,purchases,exports,corrections,zeros,legacy):
                hidden.hide()
            self.layout().addWidget(self.trace,1)
            return
        actions = row(
            menus('原单和依据', sources.findChildren(QPushButton) + [b for b in legacy.findChildren(QPushButton) if b.toolTip() != '关闭']),
            menus('采购和收货', purchases.findChildren(QPushButton)),
            menus('导入与更正', self.imports.findChildren(QPushButton) + corrections.findChildren(QPushButton)),
            menus('报表与导出', exports.findChildren(QPushButton)),
            menus('其他确认', zeros.findChildren(QPushButton)), None, button('关闭', self.reject),
        )
        self.layout().addLayout(actions)
        for group in (self.imports, sources, purchases, exports, corrections, zeros, legacy):
            group.hide()
    def refresh(self):
        if self.workspace:
            self.manual_edit.setEnabled(False)
            self.trace.reading()
            self.workspace.read_lifecycle(self)
            return
        from functools import partial
        read = partial(service.tracking_snapshot, fulfillment=True)
        self.loaded(run(self, read, (self.host.work_repository.path, self.head), '读取生命周期对照'))

    def loaded(self, view):
        self.view = view
        self.full_flow = self.view.get('flow_version') == 2
        if not self.workspace:
            self.product_rows = service.flow_rows(self.view) if self.full_flow else self.view['rows']
            self.model.headers = service.FLOW_HEADERS if self.full_flow else service.HEADERS
            self.differences.model().item(2).setEnabled(self.full_flow)
            if not self.full_flow and self.differences.currentIndex() == 2:
                self.differences.setCurrentIndex(0)
            self.filter_products()
            self.display_view()
        next_stage = self.view['next']
        status = self.view['status']
        if status=='已收齐':
            from fulfillment_detail import receipt_explanation
            comparison=receipt_explanation({'fulfilment_facts':self.view.get('fulfillment_facts',{})})
            status='单据已齐'+(' · '+comparison if comparison else '')
        self.note.setText(status + ' · ' + (self.view.get('note') or ('下一步：导入'+io.TITLES[next_stage]
                           if next_stage else '资料已留存')) + ('；已有旧版回传资料，原版本继续保留。'
                           if self.view['legacy_return'] else ''))
        for s,b in self.views.items():b.setEnabled(bool(self.view['documents'].get(s)))
        for s,b in self.exports.items():b.setEnabled(bool(self.view['documents'].get(s)) and not self.head.get('deleted'))
        for s,b in self.rechecks.items():
            b.setEnabled(bool(self.view['documents'].get(s)) and not self.head.get('deleted')
                         and not (s == 'receipt' and self.view.get('retained_receipt')))
        for s,b in self.zeros.items():b.setEnabled(not self.head.get('deleted'))
        self.imports.setEnabled(not self.head.get('deleted'));self.export_confirmation.setEnabled(not self.head.get('deleted'))
        self.payment_reference_btn.setEnabled(not self.head.get('deleted') and bool(self.view['documents']['payment']))
        self.ax_purchase.setEnabled(not self.head.get('deleted') and bool(self.view['documents']['payment']))
        self.ax_receipt.setEnabled(not self.head.get('deleted') and bool(self.view['documents']['payment'] or self.view.get('linked_purchase')))
        self.manual_edit.setEnabled(not self.head.get('deleted') and self.head['revision']==self.head.get('current_revision',self.head['revision']))
        if self.workspace:
            self.trace.use_view(view)
            self.workspace.overview.update_lifecycle(view)
            self.workspace.set_identity(view['status'])

    def filter_products(self, *_):
        kind = self.differences.currentIndex()
        rows = self.product_rows
        if kind == 5:
            reduced = set(self.view['reduced_skus'])
            rows = [r for r in rows if r[0] in reduced]
        elif kind:
            columns = (7, 8, 9, 10) if self.full_flow else (6, None, 7, 8)
            column = columns[kind-1]
            if column is not None:
                rows = [r for r in rows if r[column] is not None and (r[column] < 0 if kind == 1 else r[column] != 0)]
        self.model.replace(rows)
        self.model.filter(self.search.text())

    def display_view(self, *_):
        mode = self.view_picker.currentIndex()
        if not self.workspace:
            self.contents.setCurrentIndex(int(bool(mode)))
        if not mode or not hasattr(self,'view'):
            return
        from fulfillment_data import STAGE_NAMES
        from fulfillment_layout import currency, quantity, text
        from analytics_stage_totals import finite_number

        metric, caption = (('quantity', '数量'), ('skus', 'SKU款数'), ('value', '货值'))[mode-1]
        self.summary_model.headers = ['环节', '状态', '记录时间', caption, '差额', '转化率', '版本', '依据']
        render = currency if metric == 'value' else quantity
        facts = self.view['fulfillment_facts']
        rows = []
        prior = None
        for stage, title in STAGE_NAMES.items():
            fact = facts.get(stage, {})
            state = fact.get('state') or ('已确认' if fact else '待核' if self.view['present'].get(stage) else '—')
            source = fact.get('source') or ''
            if stage == 'allocation':
                source = source or '库存分配工作台可查原批与减量商品'
            elif stage == 'purchase':
                source = source or '采购与收货工具可查原单'
            elif stage == 'return' and self.view.get('legacy_return') and not fact:
                source = '原签发快照中的旧回传资料'
            if metric == 'value' and fact.get('value') is not None:
                origin = {'model': '原模型货值', 'signed': '签发货值', 'return': '签发价估值',
                          'operations': '签发价估值', 'allocation': '分配采用价', 'jst_order': '聚水潭原单金额',
                          'payment': '实际付款金额', 'receipt': '平台实收入库额'}.get(stage)
                if origin:
                    source = ' · '.join(filter(None, (origin, source)))
            value = finite_number(fact.get(metric))
            comparable = (prior is not None and value is not None
                          and ((stage in ('return', 'operations') and not (metric == 'value' and fact.get('unpriced')))
                               or (stage == 'receipt' and metric != 'value' and fact.get('purchase'))))
            delta = value - prior if comparable else None
            rate = f'{value/prior:.1%}' if comparable and prior else '—'
            rows.append([title, state, text(fact.get('saved')), render(value) + ('（部分）' if
                         metric == 'value' and value is not None and fact.get('unpriced') else ''),
                         render(delta), rate, f"V{fact['version']:03d}" if fact.get('version') else '—', text(source)])
            prior = value if metric != 'value' or not fact.get('unpriced') else None
        self.summary_model.replace(rows)

    def payment_references(self):
        from payment_references_ui import edit_reference
        receipt=edit_reference(self,self.host,self.head)
        if receipt:self.note.setText('已保存聚水潭内部订单号：'+receipt['number']+'；付款和采购依据未变。')
    def open_ax_purchase(self):
        from aoxiang_purchase_ui import open_purchase
        if open_purchase(self,self.host,self.head):
            self.refresh()
    def open_jst_manual(self):
        from jst_manual_order import order_keys
        from jst_manual_order_ui import open_manual_order
        open_manual_order(self,self.host,order_keys(self.host.work_repository.path,self.head))
    def open_ax_receipt(self):
        from aoxiang_receipt_ui import open_receipts
        if open_receipts(self,self.host,self.head):self.refresh()
    def document(self,stage):
        d=Document(self,self.host,self.head,stage);d.exec()
        if d.changed:self.refresh()
    def correct(self):
        from order_amendments_ui import choose_stage
        saved=choose_stage(self,self.host,self.head,self.view)
        if isinstance(saved,dict) and saved.get('signed'):
            from application_window import invalidate_home
            self.host.tracking_stale = True
            invalidate_home(self.host, signed=True)
            version = saved.get('child_revision') or saved['revision']
            QMessageBox.information(self,'签发更正已保存',f"本仓单已保存 V{version:03d}，可从订单跟踪打开新版本。")
            if self.workspace:
                self.workspace.accept()
            else:
                self.accept()
        elif saved:self.refresh()
    def recheck(self,stage,zero=False):
        if review_again(self,self.host,self.head,stage,zero):self.refresh()
    def legacy_returns(self):
        from feedback_ui import FeedbackDialog
        FeedbackDialog(self,self.host,self.head,readonly=True).exec();self.refresh()
    def legacy_purchases(self):
        from purchase_ui import PurchaseLibrary
        PurchaseLibrary(self,self.host).exec()
