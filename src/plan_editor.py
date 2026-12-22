"""Plan membership, transient scope and source-aware field editing."""
import copy
import uuid
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox,QComboBox,QDialog,QHBoxLayout,QLineEdit,
    QListWidget,QListWidgetItem,QMessageBox,QTableWidget,QTableWidgetItem,QVBoxLayout)
from ui_controls import button,label
from interaction_ui import confirm
from configuration_ui import fit_dialog
import parameter_presets as pp
import plan_parameters as local
import replenishment_plans as plans
from work_repository import Conflict

YES=Qt.CheckState.Checked
NO=Qt.CheckState.Unchecked


def line(layout,*items):
    bar=QHBoxLayout()
    for item in items:
        if item is None:bar.addStretch()
        else:bar.addWidget(item)
    layout.addLayout(bar)


def review(parent,rows,action,note):
    d=QDialog(parent)
    d.setWindowTitle('核对补货计划 · '+(action or '查看差异'))
    d.setObjectName('planReview')
    v=QVBoxLayout(d)
    v.addWidget(label(note,'section'))
    search=QLineEdit()
    search.setPlaceholderText('搜索店名、仓、字段或原因 · 仅筛选差异，不改变保存范围')
    v.addWidget(search)
    t=QTableWidget(len(rows),6)
    t.setHorizontalHeaderLabels(['范围','门店 / 安排','字段','原值','拟用值','原因及影响'])
    t.setEditTriggers(t.EditTrigger.NoEditTriggers)
    t.setWordWrap(False)
    for i,r in enumerate(rows):
        for j,x in enumerate(r):
            item=QTableWidgetItem(str(x))
            item.setToolTip(str(x))
            t.setItem(i,j,item)
    for col,width in enumerate([110,224,206,140,155,360]):t.setColumnWidth(col,width)
    t.horizontalHeader().setStretchLastSection(True)
    def find(text):
        for i,r in enumerate(rows):t.setRowHidden(i,text.lower() not in ' '.join(map(str,r)).lower())
    search.textChanged.connect(find)
    v.addWidget(t,1)
    line(v,button('返回修改' if action else '关闭',d.reject),None,
         label(f'共 {len(rows)} 条 · 当前作业、历史和已冻结任务保持原值'),
         button(action,d.accept,True) if action else None)
    fit_dialog(d,1250,650)
    return bool(d.exec())


class Members(QDialog):
    def __init__(self,parent):
        super().__init__(parent)
        self.setWindowTitle('管理门店与执行顺序')
        layout=QVBoxLayout(self)
        layout.addWidget(label('这里的勾选决定计划成员。取消勾选将移出该店及计划内指定值。顺序仅由上移、下移改变。'))
        self.search=QLineEdit()
        self.search.setPlaceholderText('查找门店名称或编码')
        layout.addWidget(self.search)
        self.list=QListWidget()
        layout.addWidget(self.list,1)
        self.rows={r['code']:r for r in parent.rows}
        self.names={**{s:r['name'] for s,r in self.rows.items()}}
        for s,n in plans.available(parent.host).items():self.names.setdefault(s,n)
        for code,name in self.names.items():
            count=len(local.paths(self.rows.get(code,{})))
            item=QListWidgetItem(name+' · '+code+(f'    本计划指定 {count} 项' if count else ''))
            item.setData(Qt.ItemDataRole.UserRole,code)
            item.setCheckState(YES if code in self.rows else NO)
            self.list.addItem(item)
        self.note=label('')
        self.list.itemChanged.connect(self.update_note)
        self.search.textChanged.connect(self.find)
        line(layout,button('加入筛选结果',lambda:self.mark(YES)),button('移出筛选结果',lambda:self.mark(NO)),
             None,button('↑ 上移',lambda:self.move(-1)),button('↓ 下移',lambda:self.move(1)))
        layout.addWidget(self.note)
        line(layout,button('取消',self.reject),None,button('核对成员',self.accept,True))
        self.update_note()
        fit_dialog(self,800,650)

    def items(self):
        return [self.list.item(i) for i in range(self.list.count())]

    def mark(self,state):
        self.list.blockSignals(True)
        for i in self.items():
            if not i.isHidden():i.setCheckState(state)
        self.list.blockSignals(False)
        self.update_note()

    def find(self,text):
        for i in self.items():i.setHidden(text.lower() not in i.text().lower())

    def update_note(self):
        selected={i.data(Qt.ItemDataRole.UserRole) for i in self.items() if i.checkState()==YES}
        removed=self.rows.keys()-selected
        count=sum(len(local.paths(self.rows[s])) for s in removed)
        self.note.setText(f'保留 {len(selected & self.rows.keys())} 家 · 新增 {len(selected-self.rows.keys())} 家 · '
                          f'移出 {len(removed)} 家及 {count} 项指定 · 定时引用 {len(self.parent().links)} 份')

    def move(self,delta):
        i=self.list.currentRow()
        if self.search.text():
            self.note.setText('请清空搜索后按完整顺序移动')
        elif i>=0 and 0<=i+delta<self.list.count():
            self.list.insertItem(i+delta,self.list.takeItem(i))
            self.list.setCurrentRow(i+delta)

    def value(self):
        codes=[i.data(Qt.ItemDataRole.UserRole) for i in self.items() if i.checkState()==YES]
        return [self.rows.get(s,dict(code=s,name=self.names[s],preset_id=None)) for s in codes]


def cycles(p,wh):
    pair=p['config']['warehouses'].get(wh)
    return f'{pair[0]:g} / {pair[1]:g} 天' if pair else '未配置'


class StorePlanEditor(QDialog):
    PAGE=40
    def __init__(self,host,value=None,copying=False):
        super().__init__(host)
        self.host=host
        self.repo=host.work_repository
        self.expected=None if copying else value
        self.saved=None
        self.updates={}
        self.undo_stack=[]
        self.selected=set()
        self.rows=copy.deepcopy((value or {}).get('stores',[]))
        self.page=0
        self.op=None
        self.busy=False
        self.stale=False
        self.data=pp.snapshot(self.repo)
        self.links=local.schedules(self.repo.path,(self.expected or {}).get('id'))
        self.setWindowTitle('补货计划 · 编辑门店与本计划参数')
        self.name=QLineEdit(value['name']+(' 副本' if copying else '') if value else '')
        self.name.setPlaceholderText('请输入计划名称')
        self.note=QLineEdit((value or {}).get('note',''))
        self.note.setPlaceholderText('计划备注（可选）')
        v=QVBoxLayout(self)
        line(v,label('计划名称'),self.name,self.note,button('管理门店',self.members))
        self.count=label('','section')
        v.addWidget(self.count)
        self.search=QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText('搜索门店名称或编码')
        self.sort=QComboBox()
        self.sort.addItems(['按执行顺序','按门店名称','按编码倒序'])
        self.all=QCheckBox('含隐藏门店')
        line(v,self.search,self.sort,button('选中筛选结果',lambda:self.check_visible(True)),
             button('清空处理选择',lambda:self.check_visible(False)),self.all)
        headers=['调参','顺序','门店 · 编码','参数来源','指定项','山东备货 / 到货','河北备货 / 到货','单店操作']
        self.table=QTableWidget(0,len(headers))
        t=self.table
        t.setHorizontalHeaderLabels(headers)
        t.setEditTriggers(t.EditTrigger.NoEditTriggers)
        t.verticalHeader().hide()
        t.setWordWrap(False)
        for col,w in enumerate([56,56,236,172,74,150,150,126]):t.setColumnWidth(col,w)
        t.horizontalHeader().setStretchLastSection(True)
        t.verticalHeader().setDefaultSectionSize(40)
        from joined_filter_ui import FilterBar,columns
        self.joined=FilterBar('plan.adjust.scope',columns(headers[1:7]),self,compact=True,
                              scope_note='筛选不改成员。默认只调整筛选内已选门店，含全部命中页。')
        self.joined.changed.connect(self.filter)
        v.addWidget(self.joined)
        v.addWidget(t,1)
        self.pager=label('')
        self.prev=button('上一页',lambda:self.jump(-1))
        self.next=button('下一页',lambda:self.jump(1))
        self.batch=QComboBox()
        self.batch.setPlaceholderText('选择公共方案')
        self.batch.setMinimumWidth(130)
        self.batch.setMaximumWidth(240)
        self.batch.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.sources()
        self.reset_base=QCheckBox('切换时清空指定')
        line(v,self.pager,self.prev,self.next,None,button('另存公共方案',self.save_as),button('新建参数方案',self.create))
        self.adjust=button('批量调整参数',self.edit_fields,True)
        line(v,self.adjust,self.batch,self.reset_base,button('应用已有方案',self.choose),button('恢复跟随门店默认',self.restore))
        self.feedback=label('只影响本计划，先选择要调整的门店。新增或移出请用「管理门店」。','muted')
        if not value:self.feedback.setText('先点「管理门店」添加计划成员，再逐店或批量调整。')
        if value and value.get('parameter_mode')!=pp.MODE:self.feedback.setText('转换旧版计划，原值与逐店新值请在保存前核对。取消不转换。')
        v.addWidget(self.feedback)
        self.undo_button=button('撤销上一步',self.undo)
        self.submit=button('核对并保存计划',self.save,True)
        line(v,button('取消',self.reject),self.undo_button,button('查看差异',self.inspect),None,self.submit)
        t.itemChanged.connect(self.check)
        self.all.toggled.connect(self.summary)
        self.search.textChanged.connect(self.filter)
        self.sort.currentIndexChanged.connect(self.filter)
        self.name.textChanged.connect(self.summary)
        self.note.textChanged.connect(self.summary)
        self.fill()
        fit_dialog(self,1210,785)

    def sources(self):
        self.options=pp.visible(self.data)
        self.batch.clear()
        for pid,p in self.options.items():
            self.batch.addItem(p['name']+f" V{p['version']} · {pid[:6]}",pid)
        self.batch.setCurrentIndex(-1)
        self.batch.setPlaceholderText('选择公共方案' if self.options else '暂无公共方案')

    def value(self):
        d=copy.deepcopy(self.expected or {})
        for key in ('_plan_mapping','_resolved_presets','parameter_fields'):d.pop(key,None)
        d.update(name=self.name.text().strip(),note=self.note.text().strip(),stores=copy.deepcopy(self.rows),
                 parameter_mode=pp.MODE,config=d.get('config') or local.schema.standard())
        if self.expected and self.expected.get('parameter_mode')!=pp.MODE:d['config']=local.schema.standard()
        return d

    def summary(self,*_):
        visible=self.selected & self.hits
        hidden=len(self.selected-visible)
        self.all.setEnabled(bool(hidden))
        self.all.setText(f'含隐藏 {hidden} 家')
        size=len(self.selected) if self.all.isChecked() else len(visible)
        self.adjust.setText(f'批量调整参数 · {size} 家')
        old=self.expected or {}
        previous={s['code']:s for s in old.get('stores',[])}
        current={s['code']:s for s in self.rows}
        added=len(current.keys()-previous.keys())
        removed=len(previous.keys()-current.keys())
        changed=sum(previous[s]!=current[s] for s in current.keys()&previous.keys())
        dirty=self.value()!=self.expected or self.updates
        self.count.setText(f'计划内 {len(self.rows)} 家 · 已选 {len(self.selected)} 家（筛选内 {len(visible)}，隐藏 {hidden}）'
             f' · 新增 {added} / 移出 {removed} / 调参 {changed} · 定时引用 {len(self.links)} · 待核 {len(self.invalid)} · '+('未保存' if dirty else '已保存'))
        self.undo_button.setEnabled(bool(self.undo_stack))

    def check(self,item):
        if item.column()!=0:return
        s=item.data(Qt.ItemDataRole.UserRole)
        if item.checkState()==YES:self.selected.add(s)
        else:self.selected.discard(s)
        self.all.setChecked(False)
        self.summary()

    def check_visible(self,on):
        if on:self.selected.update(self.hits)
        else:self.selected.clear()
        self.all.setChecked(False)
        self.render()
        self.feedback.setText('处理选择已更新，计划成员和执行顺序保持不变。')

    def fill(self):
        self.cells={}
        self.invalid={}
        merged={**self.data,'stores':{**self.data['stores'],**local.default_edits(self.data,self.updates)[1]}}
        for i,r in enumerate(self.rows,1):
            s=r['code']
            try:
                p=local.effective(merged,r)
                local.pm.bind(p,merged['mapping'])
                values=[local.source(merged,r),len(local.paths(r)),cycles(p,'山东仓'),cycles(p,'河北仓')]
            except ValueError as e:
                self.invalid[s]=str(e)
                values=['待核 · 请换来源',len(local.paths(r)),'待核','待核']
            self.cells[s]=[i,local.who(r),*values]
        self.filter(keep=True)

    def filter(self,*_,keep=False):
        if not keep:self.page=0
        self.all.setChecked(False)
        q=self.search.text().strip().lower()
        rows=[s for s,c in self.cells.items() if q in c[1].lower()]
        self.visible=self.joined.match_cells(rows,lambda s:self.cells[s],lambda s:s)
        if self.sort.currentIndex()==1:self.visible=sorted(self.visible,key=lambda s:self.cells[s][1])
        elif self.sort.currentIndex()==2:self.visible=sorted(self.visible,reverse=True)
        self.hits=set(self.visible)
        self.render()

    def jump(self,delta):
        self.page+=delta
        self.render()

    def render(self):
        pages=max(1,(len(self.visible)+self.PAGE-1)//self.PAGE)
        self.page=max(0,min(self.page,pages-1))
        self.prev.setEnabled(self.page>0)
        self.next.setEnabled(self.page<pages-1)
        self.pager.setText(f'筛选 {len(self.visible)} 家 · {self.page+1} / {pages} 页')
        t=self.table
        scroll=t.verticalScrollBar().value()
        t.blockSignals(True)
        rows=self.visible[self.page*self.PAGE:][:self.PAGE]
        t.setRowCount(len(rows))
        for i,s in enumerate(rows):
            pick=QTableWidgetItem()
            pick.setFlags(Qt.ItemFlag.ItemIsEnabled|Qt.ItemFlag.ItemIsUserCheckable)
            pick.setData(Qt.ItemDataRole.UserRole,s)
            pick.setCheckState(YES if s in self.selected else NO)
            t.setItem(i,0,pick)
            for j,shown in enumerate(self.cells[s],1):
                value=QTableWidgetItem(str(shown))
                value.setToolTip(self.invalid.get(s,str(shown)))
                t.setItem(i,j,value)
            t.setCellWidget(i,7,button('查看 / 调整',lambda checked=False,code=s:self.edit_fields(code=code)))
        t.blockSignals(False)
        t.verticalScrollBar().setValue(scroll)
        self.summary()

    def targets(self):
        rows=[s for s in self.rows if s['code'] in self.selected and (s['code'] in self.hits or self.all.isChecked())]
        if not rows:self.feedback.setText(f'先选择要调整的可见门店。计划内仍有 {len(self.rows)} 家。')
        return rows

    def stage(self, rows, updates, count, *, parent=None, purpose='调整参数'):
        before=self.value()
        new={**before,'stores':rows}
        differences=local.differences(self.data,before,new,updates,self.links)
        current={s['code']:s for s in self.rows}
        changed={r['code'] for r in rows if r!=current.get(r['code'])}
        changed.update(current.keys()-{r['code'] for r in rows})
        changed.update(s for s in updates if updates[s]!=self.updates.get(s))
        if purpose=='管理门店' and rows!=self.rows:
            changed.update(r['code'] for i,r in enumerate(rows) if i>=len(self.rows) or r!=self.rows[i])
        if not changed:
            self.feedback.setText(f'{count} 家设置相同，本次没有变化。要改天数请点「批量调整参数」。')
            return True
        intro=f'{purpose} · 修改 {len(changed)} 家，{max(0,count-len(changed))} 家相同。'
        if updates:intro+=' 含已勾选的长期默认，保存前还须单独确认。'
        else:intro+=' 仅影响本计划，尚未保存。'
        if not review(parent or self,differences,'应用到计划草稿',intro):return False
        self.undo_stack.append((self.rows,self.updates,self.selected.copy()))
        self.rows,self.updates=rows,updates
        self.selected.intersection_update(r['code'] for r in rows)
        self.reset_base.setChecked(False)
        self.fill()
        self.feedback.setText(f'已放入草稿 · {intro} 可撤销。')
        return True

    def members(self):
        d=Members(self)
        if d.exec():
            rows=d.value()
            keep={s['code'] for s in rows}
            try:
                self.stage(rows,{s:v for s,v in self.updates.items() if s in keep},len(rows),purpose='管理门店')
            except ValueError as e:self.warn(e)

    def undo(self):
        if not self.undo_stack:return
        self.rows,self.updates,self.selected=self.undo_stack.pop()
        self.fill()
        self.feedback.setText('已撤销上一步，成员、顺序及参数随同还原。')

    def warn(self,exc):
        lines=str(exc).splitlines() or ['请重新核对']
        self.feedback.setText('未应用 · '+lines[0][:110])
        box=QMessageBox(QMessageBox.Icon.Warning,'请核对',lines[0][:220],QMessageBox.StandardButton.Ok,self)
        if len(lines)>1 or len(str(exc))>220:box.setDetailedText(str(exc))
        box.exec()

    def edit_fields(self,*,code=None):
        from parameter_maintenance_ui import PatchDialog
        targets=[r for r in self.rows if r['code']==code] if code is not None else self.targets()
        if not targets:return
        try:
            merged=local.preview(self.data,self.value(),self.updates)[0]
            configs={r['code']:local.effective(merged,r)['config'] for r in targets}
            d=PatchDialog(self,configs,plan=True)
            d.setWindowTitle(f'调整 {self.name.text()} · '+(local.who(targets[0]) if len(targets)==1 else f'已选 {len(targets)} 家'))
            d.layout().insertWidget(0,label('默认仅用于当前计划，不改变门店长期默认和其他计划。勾选字段后指定值，或恢复跟随来源。','section'))
            fixed=[local.who(r)+' · '+local.describe(r) for r in targets if local.paths(r)]
            if fixed:
                summary=label('已指定 '+str(len(fixed))+' 家 · '+fixed[0][:76],'muted')
                summary.setToolTip('\n'.join(fixed))
                d.layout().insertWidget(1,summary)
            def prepare(patch,also):
                rows=[local.set_fields(r,patch) if r['code'] in configs else r for r in self.rows]
                updates=copy.deepcopy(self.updates)
                for s in configs:
                    if also:updates.setdefault(s,{}).update(patch)
                    elif s in updates:
                        for key in patch:updates[s].pop(key,None)
                        if not updates[s]:updates.pop(s)
                return self.stage(rows,updates,len(targets),parent=d,purpose=f'调整 {len(patch)} 项')
            d.on_review=prepare
            fit_dialog(d,1110,730)
            d.exec()
        except ValueError as e:self.warn(e)

    def choose(self):
        if not self.targets():return
        pid=self.batch.currentData()
        if pid is None:
            self.feedback.setText('请先选择公共方案。' if self.options else '暂无公共方案，可点「新建参数方案」或直接「批量调整参数」。')
            return
        self.switch(pid,self.reset_base.isChecked())

    def restore(self):
        self.switch(None,True)

    def switch(self,pid,clear):
        ids={r['code'] for r in self.targets()}
        if not ids:return
        rows=copy.deepcopy(self.rows)
        for item in rows:
            if item['code'] in ids:
                item['preset_id']=pid
                if clear:item.pop(local.KEY,None)
        updates={s:v for s,v in self.updates.items() if not clear or s not in ids}
        try:
            self.stage(rows,updates,len(ids),purpose='恢复跟随门店默认' if not pid else
                 ('切换并清空指定' if clear else '切换方案，保留原指定'))
        except ValueError as e:self.warn(e)

    def create(self):
        if getattr(self.host,'readonly',False):return self.warn('只读作业不能新建公共方案')
        from parameter_preset_ui import PresetLibrary
        library=PresetLibrary(self.host)
        try:library.create()
        finally:library.deleteLater()
        self.reload_sources()

    def reload_sources(self):
        fresh=pp.snapshot(self.repo)
        # Incorporate newly created options, never accept a changed basis implicitly.
        existing={p['id'] for p in self.data['presets']}
        self.data['presets'].extend(p for p in fresh['presets'] if p['id'] not in existing)
        self.sources()
        self.feedback.setText('已刷新公共方案。计划草稿保留，未自动切换。')

    def save_as(self):
        targets=self.targets()
        if not targets:return
        if getattr(self.host,'readonly',False):return self.warn('只读作业不能另存方案')
        dialog=QDialog(self)
        dialog.setWindowTitle('另存公共参数方案')
        v=QVBoxLayout(dialog)
        v.addWidget(label('请明确选择一店的完整参数。单独保存后不会自动绑定，取消计划也会保留该新方案。'))
        stores=QComboBox()
        for item in targets:stores.addItem(local.who(item),item['code'])
        if len(targets)>1:stores.setCurrentIndex(-1)
        stores.setPlaceholderText('选择唯一来源门店')
        title=QLineEdit()
        title.setPlaceholderText('新公共方案名称')
        v.addWidget(stores)
        v.addWidget(title)
        note=label('')
        v.addWidget(note)
        def save():
            s=stores.currentData()
            if not s:return note.setText('请先选择来源门店')
            try:
                data=local.preview(self.data,self.value(),self.updates)[0]
                item=next(r for r in targets if r['code']==s)
                c=local.pm.bind(local.effective(data,item),data['mapping'])['config']
                rows=[['公共方案',local.who(item),local.pm.title(f),'—',local.show_value(c,f),'新方案 · '+title.text()]
                      for f in local.pm.fields([c])+local.pm.fields([c],'common')]
                if not review(dialog,rows,'确认另存','只新建完整参数方案，不含预算、路由及计划成员。不覆盖同名方案。'):return
                pp.save(self.repo,title.text(),c,unique_name=True)
                dialog.accept()
            except Exception as exc:note.setText(str(exc))
        line(v,button('取消',dialog.reject),button('核对新方案',save,True))
        fit_dialog(dialog,570,300)
        if dialog.exec():self.reload_sources()

    def inspect(self):
        self.save(view_only=True)

    def save(self,*,view_only=False):
        if self.busy or self.saved:return
        self.busy=True
        try:
            from business_ui import run
            if self.op:
                found=local.recover(self.repo,self.op)
                if found:return self.finish(found['result'])
                self.op=None
            value=self.value()
            plans.validate(value)
            if not view_only and getattr(self.host,'readonly',False):raise ValueError('当前只读，不允许保存')
            fresh=pp.snapshot(self.repo)
            current=self.expected
            if current:
                current=next((p for p in fresh['plans'] if p['id']==current['id']),None)
                if current is None:raise Conflict('原计划已删除。请保留本次输入，取消后核对原计划。')
            links=local.schedules(self.repo.path,(current or {}).get('id'))
            try:
                local.check_inputs(self.data,fresh,value,self.expected)
                if links!=self.links:raise Conflict('定时引用已变化，请核对新差异')
            except Conflict as exc:
                # Keep edits visible. A later explicit review compares against the new committed version.
                self.expected=current
                self.data,self.links=fresh,links
                self.sources()
                self.stale=True
                self.fill()
                self.feedback.setText(str(exc)+' 再次核对时将对照最新版本。')
                return
            rows=local.differences(fresh,current,value,self.updates,links)
            if not rows:
                self.feedback.setText('没有变化，版本、保存记录和原作业均保持不变。')
                return
            caption=f"{value['name']} · {len(self.rows)} 家 · 定时引用 {len(links)} 份 · 以后新采用时生效"
            if self.stale:caption='原依据已变化，请逐项核对新差异。'+caption
            if not review(self,rows,None if view_only else '确认保存计划',caption):return
            if self.updates and not confirm(self,'确认长期默认变更',
                f'同时修改 {len(self.updates)} 家门店长期默认的勾选字段，影响其他跟随计划以后的作业。继续保存？'):return
            self.op=uuid.uuid4().hex
            result=run(self,local.commit,(self.repo.path,value,current,fresh,self.updates,self.op,links),
                       '保存补货计划',cancellable=False)
            self.finish(result)
        except Exception as exc:
            if self.op:
                try:
                    found=local.recover(self.repo,self.op)
                    if found:return self.finish(found['result'])
                except Exception:
                    self.feedback.setText('保存回执待核对 · '+self.op+'，请在计划库查看原操作。')
                    return
            self.warn(exc)
        finally:self.busy=False

    def finish(self,result):
        self.saved=result
        message=f"{result['name']} 已保存 · V{result['revision']:03d} · 下次采用生效，正在办理的作业保持原参数。"
        self.host.plan_saved_notice=(result['id'],message)
        if hasattr(self.host,'status'):self.host.status.setText(message)
        try:local.marker(self.repo.path,self.op).unlink(missing_ok=True)
        except OSError:pass
        self.accept()
