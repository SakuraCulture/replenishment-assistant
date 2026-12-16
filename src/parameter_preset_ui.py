"""Business-facing preset library, store assignment and per-store plan editor."""
import copy
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QHBoxLayout,QLineEdit,QTableWidget,QTableWidgetItem,
                              QComboBox,QMessageBox,QHeaderView,QCheckBox)
from ui_controls import button,label
from interaction_ui import confirm,review_rows
import parameter_presets as pp
import replenishment_plans as plans


def title(p):return '系统默认参数（不可删除）' if p['id']=='standard' else p['name']


class PresetLibrary(QDialog):
    def __init__(self,host, *, reorganized=False):
        super().__init__(host);self.host=host;self.repo=host.work_repository;self.reorganized=reorganized
        self.setWindowTitle('参数预案');self.resize(1000,650)
        v=QVBoxLayout(self);v.addWidget(label('完整参数预案 · 分类参数、通用参数、分仓备货与到货天数','section'))
        v.addWidget(label('分类映射全局共用。保存修改用于后续采用；当前作业、历史签发不变。主从仓与预算在门店独立设置。','muted'))
        self.table=QTableWidget(0,4);self.table.setHorizontalHeaderLabels(['参数预案','版本','门店默认引用','补货预案指定引用'])
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows);self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers);self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch);v.addWidget(self.table,1)
        row=QHBoxLayout()
        for text,fn in [('新建参数预案',self.create),('查看参数',self.view),('复制新建',lambda:self.edit(True)),('编辑预案',self.edit),('删除预案',self.remove),('关闭',self.accept)]:row.addWidget(button(text,fn))
        v.addLayout(row);self.refresh()
    def refresh(self):
        self.data=pp.snapshot(self.repo);self.values=list(pp.visible(self.data).values());self.table.setRowCount(len(self.values))
        for n,p in enumerate(self.values):
            stores,refs=pp.references(self.data,p['id'])
            for col,value in enumerate((title(p),p['version'],len(stores),len(refs))):self.table.setItem(n,col,QTableWidgetItem(str(value)))
        self.table.selectRow(0)
    def current(self):
        n=self.table.currentRow();return self.values[n] if 0<=n<len(self.values) else None
    def view(self):
        p=self.current()
        if p:
            from parameter_ui import ParameterDialog
            if self.reorganized:
                from configuration_actions import view_preset
                view_preset(self.host, p)
                return
            ParameterDialog(self.host,p['config'],p,scope=title(p),readonly=True).exec()
    def create(self):self.edit(True,preset={**pp.resolve(self.data,'standard'),'name':'新参数预案'})
    def edit(self,copying=False,preset=None):
        p=preset or self.current()
        if not p:return
        if p['id']=='standard' and not copying:
            QMessageBox.information(self,'系统默认只读','请使用“复制新建”。系统默认参数始终保留。');return
        from parameter_ui import ParameterDialog
        d=ParameterDialog(self.host,p['config'],p,scope='所选参数预案 · '+title(p),intent='plan')
        if self.reorganized:
            from configuration_actions import strategy_tabs
            strategy_tabs(d)
        d.setWindowTitle('复制新建参数预案' if copying else '编辑参数预案')
        name=QLineEdit(p['name']+' 副本' if copying else p['name']);name.setPlaceholderText('参数预案名称');d.layout().insertWidget(0,name)
        from PySide6.QtWidgets import QPushButton
        for b in d.findChildren(QPushButton):
            if b.text()=='采用到计划表单':b.setText('核对并保存参数预案')
        if d.exec()!=QDialog.DialogCode.Accepted:return
        try:
            codes,refs=pp.references(self.data,p['id']) if not copying else ([],[])
            if not confirm(self,'保存参数预案',f'保存“{name.text()}”。后续采用时影响 {len(codes)} 家门店默认、{len(refs)} 条补货预案指定；当前作业与历史保持不变。'):return
            pp.save(self.repo,name.text(),d.config,None if copying else p['id'],self.data);self.refresh()
        except Exception as exc:QMessageBox.warning(self,'预案未保存',str(exc))
    def remove(self):
        p=self.current()
        if not p:return
        if p['id']=='standard':QMessageBox.information(self,'不能删除','系统默认参数不可删除，可复制新建其他预案。');return
        stores,refs=pp.references(self.data,p['id'])
        d=QDialog(self);d.setWindowTitle('删除参数预案 · 替换引用');v=QVBoxLayout(d)
        v.addWidget(label(f'删除“{p["name"]}”。当前作业与历史保留原参数；引用处必须选择替换预案。'))
        table=QTableWidget(len(stores)+len(refs),2);table.setHorizontalHeaderLabels(['引用位置','门店']);table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        rows=[('门店默认',self.data['stores'][s].get('name') or s) for s in stores]+[(plan['name'],item['name']) for plan,item in refs]
        for i,row in enumerate(rows):
            for j,x in enumerate(row):table.setItem(i,j,QTableWidgetItem(x))
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch);v.addWidget(table)
        choices=QComboBox()
        choices.addItem('取消引用，之后按门店默认或自动填充',pp.FOLLOW_DEFAULTS)
        for option in self.values:
            if option['id']!=p['id']:choices.addItem(title(option),option['id'])
        v.addWidget(label('将上述引用替换为：'));v.addWidget(choices)
        row=QHBoxLayout();row.addWidget(button('取消',d.reject));row.addWidget(button('确认删除并替换引用',d.accept));v.addLayout(row)
        if d.exec()!=QDialog.DialogCode.Accepted:return
        try:pp.delete(self.repo,p['id'],choices.currentData(),self.data);self.refresh()
        except Exception as exc:QMessageBox.warning(self,'预案未删除',str(exc))


def assign_defaults(scene):
    codes=scene.require()
    if not codes:return
    choose_preset(scene,scene.host,codes,'defaults');scene.refresh()


def preset_summary(p):
    import parameter_schema as schema
    import restock_policy as policy
    c=p['config'];lines=[f'参数方案：{p["name"]}']
    lines += [f'{w}：备货 {v[0]:g} 天，到货 {v[1]:g} 天' for w,v in c['warehouses'].items()]
    for group,weight in c['weight_profiles'].items():
        prob=schema.profile_values(c,group)['probability']
        lines.append(f'{group}：最近7天权重 {weight["w1"]*100:g}%，此前7天 {weight["w2"]*100:g}%；库存目标分位概率 {prob*100:g}%')
    lines += [f'一箱例外：'+('开启' if c['exception'] else '关闭'),policy.summary(c)]
    return '\n'.join(lines)


def commit_preset_selection(host,codes,p,data,scope,current,save_default=False):
    """Freeze current values; validate preview before saving defaults or changing UI."""
    import store_parameter_ui as imports
    import parameter_schema as schema
    from store_parameter_import import base
    if scope not in ('defaults','current'):raise ValueError('应用范围无效')
    if scope=='current':
        if host.readonly or host.worker is not None:raise ValueError('历史只读或正在计算，不能应用本次参数')
        latest=imports.capture(host,{'rows':[{'code':s} for s in codes]})['current']
        if latest!=current:raise ValueError('本次门店设置在预览后变化，请重新核对')
        if any(s not in current for s in codes):raise ValueError('本次尚未载入全部所选门店')
    pp.check(pp.snapshot(host.work_repository),data)
    # Preserving a store's mapping must not leave it referencing a missing group.
    for bases in ([data['stores']] if scope=='defaults' else [current]+([data['stores']] if save_default else [])):
        for s in codes:
            target=copy.deepcopy(p['config']);target['category_profiles']=copy.deepcopy((bases.get(s) or base())['preset']['config']['category_profiles'])
            try:schema.validate(target)
            except ValueError as exc:raise ValueError(f'{s}：方案与保留的分类映射不兼容，未应用。{exc}') from exc
    if scope=='defaults' or save_default:
        saved=pp.assign(host.work_repository,codes,p['id'],data)
        host.saved_store_defaults={**getattr(host,'saved_store_defaults',{}),**saved}
    if scope=='current':
        changed=[]
        for s in codes:
            config=copy.deepcopy(p['config']);config['category_profiles']=copy.deepcopy(current[s]['preset']['config']['category_profiles'])
            if pp.signature(config)!=pp.signature(current[s]['preset']['config']):changed.append(s)
            host.store_presets[s]={**copy.deepcopy(p),'config':config,'base_config':copy.deepcopy(config)}
            host.overrides[s]=copy.deepcopy(config['warehouses'])
        if changed:host.invalidate(changed)
        host.selection_changed()
        host.touch()
    for s in codes:
        if s in host.store_widgets:host.refresh_parameter_label(s)


def choose_preset(parent,host,codes,scope='current',*,preset_id=None):
    if not codes:
        QMessageBox.information(parent,'请选择门店','请先勾选需要应用参数方案的门店。');return
    if scope=='current' and (host.readonly or host.worker is not None or any(s not in host.store_widgets for s in codes)):
        QMessageBox.information(parent,'当前不能应用','请先载入所选门店，结束当前计算；历史作业只读。');return
    data=pp.snapshot(host.work_repository)
    import store_parameter_ui as imports
    current=imports.capture(host,{'rows':[{'code':s} for s in codes]})['current'] if scope=='current' else {}
    d=QDialog(parent);d.setObjectName('applyParameterPreset');d.setWindowTitle('选择门店默认参数预案' if scope=='defaults' else '应用参数方案到本次作业');d.resize(720,470);v=QVBoxLayout(d)
    v.addWidget(label(f'已选 {len(codes)} 家门店 · '+('保存以后默认，当前作业不变' if scope=='defaults' else '应用本次，变化门店需重算'),'section'))
    v.addWidget(label('供货关系、预算、全局分类映射均保留原值。','muted'))
    choices=QComboBox()
    for p in pp.visible(data).values():choices.addItem(title(p),p['id'])
    if not choices.count():
        QMessageBox.information(parent,'尚无参数方案','请先在“参数预案”中新建。未保存门店参数时，计算准备会自动填写。');return
    if preset_id is not None:
        index = choices.findData(preset_id)
        if index < 0:
            QMessageBox.warning(parent, '参数方案待核', '所选方案已停用或删除，请刷新。')
            return
        choices.setCurrentIndex(index)
    v.addWidget(choices)
    summary=label('');summary.setWordWrap(True);v.addWidget(summary,1)
    def refresh_summary():summary.setText(preset_summary(pp.resolve(data,choices.currentData())))
    choices.currentIndexChanged.connect(refresh_summary);refresh_summary()
    save=QCheckBox('同时保存为这些门店以后使用的默认方案');save.setVisible(scope=='current');v.addWidget(save)
    row=QHBoxLayout();cancel=button('取消',d.reject);cancel.setDefault(True);row.addWidget(cancel);row.addWidget(button('核对差异',d.accept,True));v.addLayout(row)
    if d.exec()!=QDialog.DialogCode.Accepted:return
    from interaction_rules import configuration_changes
    from store_parameter_import import base
    p=pp.resolve(data,choices.currentData());rows=[]
    for s in codes:
        old=((data['stores'].get(s) or base()) if scope=='defaults' else current[s])['preset'];target=copy.deepcopy(p['config']);target['category_profiles']=old['config']['category_profiles']
        rows.append([s,'以后默认方案' if scope=='defaults' else '本次参数方案',old['name'],title(p)])
        rows+=configuration_changes({s:old['config']},target)
        if scope=='current' and save.isChecked():
            old=(data['stores'].get(s) or base())['preset'];target=copy.deepcopy(p['config']);target['category_profiles']=old['config']['category_profiles']
            rows.append([s,'以后默认方案',old['name'],title(p)])
            rows += [[r[0],'以后默认 / '+r[1],*r[2:]] for r in configuration_changes({s:old['config']},target)]
    note='只保存以后默认；当前作业不变。' if scope=='defaults' else '应用到本次；变化门店结果失效，需要重算。'+('同时保存以后默认。' if save.isChecked() else '不修改以后默认。')
    if not review_rows(parent,'核对参数方案',['门店','参数','原值','新值'],rows,note+'供货仓、预算、分类映射及历史签发不变。','保存默认选择' if scope=='defaults' else '确认应用本次'):return
    try:commit_preset_selection(host,codes,p,data,scope,current,save.isChecked())
    except Exception as exc:QMessageBox.warning(parent,'参数方案未应用',str(exc))


def delete_configurations(parent, host, codes):
    if not codes:return
    repo=host.work_repository;data=pp.snapshot(repo)
    codes=[s for s in codes if s in data['stores']]
    if not codes:QMessageBox.information(parent,'没有可删除的配置','所选门店没有保存的配置；当前作业中的临时设置不在这里删除。');return
    rows=[]
    for s in codes:
        r=data['stores'][s];u=r['ui'];budget=u.get('amount','') if u.get('mode')==2 else '不限预算' if u.get('mode')==1 else '未指定'
        rows.append([r.get('name') or s,s,u.get('primary') or '未指定',u.get('secondary') or '无',budget,'整条删除'])
    if not review_rows(parent,'删除整条门店配置',['门店','门店编码','主仓','从仓','预算','处理'],rows,
        '删除所选门店整条已保存配置：补货参数、通用参数、策略、默认预案绑定、主从仓及预算。删除后从已保存配置列表移除。门店目录、独立资质/拒收记录、公共预案、当前作业及历史订单不变。新作业自动填写内置参数，供货仓和预算需重新核对；补货预案的门店名单及明确指定参数保留。','确认删除整条配置'):return
    try:
        from business_ui import run
        def remove(progress=lambda _:None,cancel=None):
            progress('正在删除所选门店整条配置…');return pp.remove_store_configurations(repo,codes,data)
        removed=run(parent,remove,(),'删除门店配置',cancellable=False)
        host.saved_store_defaults=repo.stores()
        for s in codes:
            if s in host.store_widgets:host.refresh_parameter_label(s)
        return removed
    except Exception as exc:QMessageBox.warning(parent,'门店配置未删除',str(exc))


def delete_store_defaults(scene):
    removed = delete_configurations(scene, scene.host, scene.require())
    if removed:
        scene.scope.setCurrentIndex(0)
        scene.refresh()
        scene.note.setText(f'已删除 {len(removed)} 家门店整条配置。')


def copy_store_default(scene):
    codes=scene.require()
    if len(codes)!=1:
        if codes:QMessageBox.information(scene,'请选择一家门店','选一家门店作为复制来源；保存的新预案可供多家门店选择。')
        return
    library=PresetLibrary(scene.host)
    try:library.edit(True,preset=scene.preset(codes[0]))
    finally:library.deleteLater();scene.refresh()


class StorePlanEditor(QDialog):
    def __init__(self,host,value=None,copying=False):
        super().__init__(host);self.host=host;self.expected=None if copying else value
        self.setWindowTitle('补货预案 · 每店选择参数');self.resize(1050,700)
        self.data=pp.snapshot(host.work_repository);self.options=pp.visible(self.data)
        v=QVBoxLayout(self);self.name=QLineEdit(value['name']+(' 副本' if copying else '') if value else '')
        self.name.setPlaceholderText('补货预案名称，例如青岛线');v.addWidget(self.name)
        self.note=QLineEdit(value.get('note','') if value else '');self.note.setPlaceholderText('备注（可选）');v.addWidget(self.note)
        v.addWidget(label('勾选门店，按顺序执行。各店默认跟随门店默认，也可指定完整参数预案。预算与主从仓不在这里设置。','muted'))
        if value and value.get('parameter_mode')!=pp.MODE:v.addWidget(label('正在转换旧预案：保存后不再使用旧勾选字段；请逐店核对参数选择。','section'))
        self.search=QLineEdit();self.search.setPlaceholderText('搜索门店');self.search.textChanged.connect(self.filter);v.addWidget(self.search)
        self.table=QTableWidget(0,3);self.table.setHorizontalHeaderLabels(['选择','门店','本预案采用的参数']);self.table.setColumnWidth(0,60);self.table.setColumnWidth(1,400);self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers);v.addWidget(self.table,1)
        from joined_filter_ui import table_subset
        self.joined=table_subset('presets.members',self,v,self.table,self.filter,
                                 scope='按门店名称和编码查找 · 采用全部勾选',skip=(0,2))
        chosen={i['code']:i for i in (value or {}).get('stores',[])}
        names={s:i['name'] for s,i in chosen.items()};names.update({s:n for s,n in plans.available(host).items() if s not in names})
        self.rows=[{'code':s,'name':n,'selected':s in chosen if value else s in host.selected_codes(),'preset_id':chosen.get(s,{}).get('preset_id')} for s,n in names.items()]
        self.fill()
        row=QHBoxLayout();row.addWidget(button('勾选当前筛选',lambda:self.check_visible(True)));row.addWidget(button('清空全部勾选',lambda:self.check_visible(False)));row.addWidget(button('↑ 上移',lambda:self.move(-1)));row.addWidget(button('↓ 下移',lambda:self.move(1)));v.addLayout(row)
        row=QHBoxLayout();self.batch=QComboBox();self.batch.addItem('跟随门店默认',None)
        for p in self.options.values():self.batch.addItem(title(p),p['id'])
        row.addWidget(self.batch,1);row.addWidget(button('设置所有勾选门店的参数选择',self.set_selected));v.addLayout(row)
        row=QHBoxLayout();row.addWidget(button('取消',self.reject));row.addWidget(button('保存补货预案',self.save,True));v.addLayout(row)
    def fill(self):
        self.table.setRowCount(len(self.rows))
        for i,r in enumerate(self.rows):
            check=QTableWidgetItem();check.setFlags(Qt.ItemFlag.ItemIsEnabled|Qt.ItemFlag.ItemIsUserCheckable);check.setCheckState(Qt.CheckState.Checked if r['selected'] else Qt.CheckState.Unchecked);self.table.setItem(i,0,check)
            self.table.setItem(i,1,QTableWidgetItem(r['name']+' · '+r['code']))
            from store_defaults import has_parameters
            saved=self.data['stores'].get(r['code']);default=saved['preset']['name'] if has_parameters(saved) else '未保存参数，准备时自动填写'
            box=QComboBox();box.addItem('跟随门店默认 · '+default,None)
            for p in self.options.values():box.addItem(title(p),p['id'])
            index=box.findData(r['preset_id'])
            if index<0:box.addItem('原有固定配置（兼容保留）' if r['preset_id']=='standard' else '原预案已不可用，请重新选择',r['preset_id']);index=box.count()-1
            box.setCurrentIndex(index);self.table.setCellWidget(i,2,box)
        self.filter()
    def collect(self):
        for i,r in enumerate(self.rows):r.update(selected=self.table.item(i,0).checkState()==Qt.CheckState.Checked,preset_id=self.table.cellWidget(i,2).currentData())
    def filter(self):
        text=self.search.text().lower()
        self.joined.restrict([i for i,r in enumerate(self.rows) if text in (r['name']+' '+r['code']).lower()])
    def check_visible(self,checked):
        for i in range(len(self.rows)):
            if not checked or not self.table.isRowHidden(i):self.table.item(i,0).setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
    def set_selected(self):
        for i in range(len(self.rows)):
            if self.table.item(i,0).checkState()==Qt.CheckState.Checked:
                box=self.table.cellWidget(i,2);box.setCurrentIndex(box.findData(self.batch.currentData()))
    def move(self,delta):
        i=self.table.currentRow();j=i+delta
        if 0<=i<len(self.rows) and 0<=j<len(self.rows):
            self.collect();self.rows[i],self.rows[j]=self.rows[j],self.rows[i];self.fill();self.table.setCurrentCell(j,1)
    def save(self):
        try:
            self.collect();value={'name':self.name.text().strip(),'note':self.note.text().strip(),'parameter_mode':pp.MODE,
                'stores':[{k:r[k] for k in ('code','name','preset_id')} for r in self.rows if r['selected']], 'config':__import__('parameter_schema').standard()}
            plans.validate(value)
            from business_ui import run
            self.saved=run(self,plans.persist,(self.host.work_repository.path,value,self.expected),'保存补货预案',cancellable=False);self.accept()
        except Exception as exc:QMessageBox.warning(self,'预案未保存',str(exc))
