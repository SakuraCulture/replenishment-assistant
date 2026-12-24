"""Compact hub controls; only the selected analysis page is constructed."""
from PySide6.QtCore import QDate, QSignalBlocker, Qt
from PySide6.QtWidgets import QScrollArea,QFrame,QWidget,QVBoxLayout,QHBoxLayout,QTabBar,QComboBox,QCheckBox,QMessageBox,QFileDialog,QDialog,QDialogButtonBox,QLineEdit
from ui_controls import button,label
from stockout_common import WAREHOUSES,today


class Page(QWidget):
    def __init__(self,host,entry):
        super().__init__(host);self.host,self.entry=host,entry;self.current=None;self.metadata_value={};self.last_error='';self.queries={}
        saved_view = entry.view_preferences
        self.queries.update(saved_view.get('queries', {}))
        from stockout_hub_service import MODES
        shell=QVBoxLayout(self);shell.setContentsMargins(0,0,0,0)
        self.scroll=QScrollArea();self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        shell.addWidget(self.scroll)
        self.content=QWidget()
        v=QVBoxLayout(self.content);v.setContentsMargins(8,4,8,4)
        self.scroll.setWidget(self.content)
        row=QHBoxLayout();row.addWidget(label('缺货率','title'));self.mode=QComboBox()
        for key,text in MODES.items():self.mode.addItem(text,key)
        self.mode.setCurrentIndex(2);row.addWidget(self.mode);self.warehouses={}
        for wh in WAREHOUSES:
            box=QCheckBox(wh);box.setChecked(True);row.addWidget(box);self.warehouses[wh]=box
        from stockout_common import read_json
        pref=host.repository.folder/'analysis'/'stockout-hub-selection.json'
        self.preference_error=''
        if pref.exists():
            try:
                saved=read_json(pref,8192)
                if saved.get('mode') in MODES:self.mode.setCurrentIndex(self.mode.findData(saved['mode']))
                for wh,box in self.warehouses.items():box.setChecked(wh in saved.get('warehouses',WAREHOUSES))
            except (ValueError,OSError,AttributeError,TypeError):self.preference_error='上次范围偏好未读取，请重新选择；分析结果未变。'
        self.collect=button('按所选范围采集',self.start_collect,True);row.addWidget(self.collect)
        self.stop=button('安全暂停',lambda:entry.manual_pause());row.addWidget(self.stop)
        self.background=QCheckBox('离开后继续')
        active = entry.worker and entry.worker.operation == 'hub_collect'
        self.background.setChecked(entry.background if active else entry.manual_background)
        self.background.toggled.connect(self.background_changed);row.addWidget(self.background)
        row.addWidget(button('每日计划',self.schedule));v.addLayout(row)
        row=QHBoxLayout();self.scope=label('门店范围沿用下方已采用设置；仓勾选为大仓输出范围','muted');row.addWidget(self.scope)
        self.runs=QComboBox();self.runs.setMinimumWidth(200);row.addWidget(self.runs,1)
        self.resume=button('继续原作业',self.continue_run);row.addWidget(self.resume)
        self.end=button('结束本地准备',self.end_run);row.addWidget(self.end)
        self.reuse=button('原仓资料补算大仓',self.reuse_run);row.addWidget(self.reuse)
        self.export_btn=button('统一导出',self.export);row.addWidget(self.export_btn);v.addLayout(row)
        daily=QHBoxLayout()
        daily.addWidget(button('门店缺货率日报（经营版）', self.operating_report))
        self.tabs=QTabBar();self.tabs.addTab('门店缺货');self.tabs.addTab('大仓缺货')
        daily.insertWidget(0,self.tabs,1)
        v.addLayout(daily)
        self.body=QVBoxLayout();v.addLayout(self.body,1);self.note=label('按需加载；固定剔除虚拟分类淘便考核','muted');v.addWidget(self.note)
        self.tabs.setCurrentIndex(1 if getattr(entry,'initial_kind','store')=='warehouse' else 0)
        self.tabs.currentChanged.connect(self.show_child);self.show_child(self.tabs.currentIndex())
        self.runs.currentIndexChanged.connect(self.show_run_state)
        if saved_view.get('mode') in MODES:
            self.mode.setCurrentIndex(self.mode.findData(saved_view['mode']))
        if 'warehouses' in saved_view:
            for wh, box in self.warehouses.items():
                box.setChecked(wh in saved_view['warehouses'])
    def background_changed(self,value):
        self.entry.set_manual_background(value)

    def operating_report(self):
        date = self.queries.get('store', {}).get('end', today())
        self.host.timed_workbench.edit('business_daily', dates=[date, date], manual=True)
    def save_child_view(self):
        child = self.entry.children.get(self.current)
        if child and child.page:
            page = child.page
            query = page.options()
            # Keep only the last successful expression for THIS tab. A query in
            # flight can have changed bar.plan before its results are accepted.
            query.pop('joined_filter', None)
            query.pop('joined_date', None)
            from joined_filter import pack
            session = page.joined.session
            if session.applied:
                query['joined_filter'] = pack(session.applied)
            if session.draft is not None:
                query['joined_draft'] = pack(session.draft)
            if session.previous is not None:
                query['joined_previous'] = pack(session.previous)
            if self.current == 'store':
                query.update(dimensions=page.dimensions(), only_zero=page.only_zero.isChecked(),
                             excluded=page.excluded.isChecked(), sku=page.sku.text(),
                             tab=page.tabs.currentIndex())
            else:
                query.update(tab=page.tabs.currentIndex(), detail_mode=page.mode.currentData())
            self.queries[self.current] = query

    def snapshot_view(self):
        self.save_child_view()
        return {'queries': dict(self.queries), 'mode': self.mode.currentData(), 'warehouses': self.selected()}

    def restore_child_view(self, page, kind):
        query = self.queries.get(kind)
        if query is None:
            return
        page.filters = query.get('filters', {}).copy()
        for name in ('start', 'end'):
            widget = getattr(page, name)
            with QSignalBlocker(widget):
                widget.setDate(QDate.fromString(query[name], 'yyyy-MM-dd'))
        if kind == 'store':
            with QSignalBlocker(page.view):
                page.view.setCurrentIndex(max(0, page.view.findData(query['view'])))
            for name in ('exclude_stopped', 'exclude_disabled', 'only_zero', 'excluded'):
                widget = getattr(page, name)
                with QSignalBlocker(widget):
                    widget.setChecked(query[name])
            page.sku.setText(query['sku'])
            page.restored_dimensions = query['dimensions']
            page.update_filter_note()
        else:
            page.search.setText(query.get('search', ''))
            for control, key in ((page.search_mode, 'search_mode'), (page.mode, 'detail_mode')):
                with QSignalBlocker(control):
                    control.setCurrentIndex(max(0, control.findData(query.get(key))))
        from joined_filter import unpack
        if query.get('joined_filter'):
            tree = unpack(query['joined_filter'])
            # refresh_metadata below owns the one fresh query, including counts.
            with QSignalBlocker(page.joined):
                if page.joined.apply(tree):
                    page.joined.session.applied = tree
        if 'joined_previous' in query:
            page.joined.session.previous = unpack(query['joined_previous'])
        if 'joined_draft' in query:
            page.joined.session.draft = unpack(query['joined_draft'])
        page.joined.update_strip()
        tab = query.get('tab', 0)
        with QSignalBlocker(page.tabs):
            page.tabs.setCurrentIndex(tab)
        page.joined.setVisible(tab != 3)

    def show_child(self,index):
        kind='store' if index==0 else 'warehouse'
        if self.current==kind:return
        if self.current:
            old=self.entry.children[self.current]
            if old.page:
                self.save_child_view()
                old.discard_pending('已切换分析子页',foreground_only=True)
                if old.worker and not old.background:old.pause('切换分析子页，正在安全暂停；可在原作业继续')
                # Removing from a layout leaves the widget visible. A modal or
                # busy event loop may postpone deleteLater for several frames.
                previous=old.page
                old.page=None;old.callback=None;old.generation+=1
                previous.hide()
                # The editor is anchored outside the scroll content. Retire it
                # with its own page, including any delayed draft estimate.
                panel=previous.joined.panel
                if panel is not None:
                    panel.timer.stop()
                    panel.hide()
                    panel.deleteLater()
                self.body.removeWidget(previous)
                previous.deleteLater()
        self.current=kind;child=self.entry.children[kind];child.generation+=1;child.index=self.entry.index
        child.page=child.make_page();self.body.addWidget(child.page)
        child.page.note.hide()
        for i in (0,1):
            widget=child.page.layout().itemAt(i).widget()
            if widget:widget.hide()
        page=child.page
        page.tabs.setMinimumHeight(230)
        page.joined.anchor=self
        # The hub owns collection and its warehouse scope. The independent
        # file import is still on the warehouse page.
        controls=[page.collect,page.background]
        if kind=='warehouse':
            controls.extend([page.pause,page.schedule_btn,*page.warehouses.values()])
            page.source_line.removeWidget(page.import_btn)
            page.filter_line.addWidget(page.import_btn)
        else:
            controls.extend([page.stop,page.schedule])
        for widget in controls:widget.hide()
        self.restore_child_view(page, kind)
        self.scroll.verticalScrollBar().setValue(0)
        self.scroll.horizontalScrollBar().setValue(0)
        page.refresh_metadata()
    def controls(self):
        busy=bool(self.entry.worker or any(c.worker for c in self.entry.children.values()))
        queued=bool(self.entry.queued or any(c.queued for c in self.entry.children.values()))
        self.collect.setEnabled(not busy);self.stop.setEnabled(busy or queued)
        self.export_btn.setEnabled(not busy)
        self.resume.setEnabled(not busy and self.runs.currentData() is not None);self.end.setEnabled(not busy and self.runs.currentData() is not None);self.reuse.setEnabled(not busy and self.runs.currentData() is not None)
    def refresh_metadata(self):
        self.entry.start('hub_open',{'selected_run':self.entry.selected_run},self.metadata)
    def metadata(self,value):
        self.metadata_value=value;prior=self.entry.selected_run or self.runs.currentData();self.runs.blockSignals(True);self.runs.clear()
        for r in value['runs']:
            state={'PREPARED':'待开始','RUNNING':'进行中','COMPLETE':'全部完成','PARTIAL':'部分完成','PAUSED':'已暂停','REVIEW':'需继续核对','ENDED':'已结束'}.get(r['state'],r['state'])
            self.runs.addItem(r['created'][5:16]+' · '+state+' · '+str(len(r['stores']))+'店 / '+str(len(r['warehouses']))+'仓',r['id'])
            self.runs.setItemData(self.runs.count()-1,'；'.join(r.get('errors',{}).values()),Qt.ItemDataRole.ToolTipRole)
        self.runs.setCurrentIndex(self.runs.findData(prior) if prior else 0);self.runs.blockSignals(False);self.scope.setText(f"分析已采用 {len(value['stores'])} 家门店；同日仓资料可补齐未完成的门店分层")
        self.show_run_state()
        if prior and self.runs.currentIndex()<0: self.note.setText('当前资料未找到原运行号，请重新选择，未切到其他任务。')
        self.controls()
    def show_run_state(self,*_):
        row=next((r for r in self.metadata_value.get('runs',[]) if r['id']==self.runs.currentData()),None)
        if row:
            self.entry.selected_run=row['id']
            self.completed(row)
        elif self.preference_error:self.note.setText(self.preference_error)
    def selected(self):return [w for w,b in self.warehouses.items() if b.isChecked()]
    def start_collect(self):
        def ready(plan):
            from stockout_hub_service import MODES
            text=f"{MODES[plan['mode']]}\n门店 {len(plan['stores'])} 家\n大仓输出：{'、'.join(plan['warehouses']) or '不输出'}\n所需仓资料：{'、'.join(plan['required']) or '无'}\n同仓只采一次，两个缺货率分别计算；不会更新补货侧资料。"
            if QMessageBox.question(self,'确认本次分析范围',text,QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.Cancel,QMessageBox.StandardButton.Cancel)!=QMessageBox.StandardButton.Yes:return
            from stockout_common import atomic_json
            atomic_json(self.host.repository.folder/'analysis'/'stockout-hub-selection.json',{'mode':self.mode.currentData(),'warehouses':self.selected()})
            self.entry.start('hub_collect',{'plan':plan},self.completed,background=self.background.isChecked())
        self.entry.start('hub_preview',{'mode':self.mode.currentData(),'warehouses':self.selected()},ready)
    def completed(self,row):
        names={'COMPLETE':'全部完成','PARTIAL':'已保存部分结果，可继续未完成项','PAUSED':'已安全暂停，可继续原作业','ENDED':'本地已结束；已完成结果和原平台任务保留','REVIEW':'原作业需继续核对'}
        layers=row.get('layer_status') or {}
        progress=''
        if layers:
            progress=f" · 原件 {layers['accepted']}/{layers['planned']} 店 · 已分层 {layers['layered']}/{layers['planned']} 店"
            if layers['waiting_warehouses']:
                progress+=' · 等'+'、'.join(layers['waiting_warehouses'])+'同日资料'
        if row.get('export_status'):
            progress+=' · '+row['export_status']
        self.note.setText(names.get(row['state'],row['state'])+progress+' · '+'；'.join(row.get('errors',{}).values()))
    def continue_run(self):
        if self.runs.currentData():self.entry.start('hub_collect',{'resume':self.runs.currentData()},self.completed,background=self.background.isChecked())
    def end_run(self):
        if self.runs.currentData():self.entry.start('hub_end',{'run':self.runs.currentData()},self.completed)
    def reuse_run(self):
        rid=self.runs.currentData()
        if not rid:return
        row=next((r for r in self.metadata_value.get('runs',[]) if r['id']==rid),None)
        if not row:return
        text='仅用该作业原仓资料补算，不连接平台，不更新观测日期。\n日期：'+row['day']+'\n仓：'+'、'.join(row['required'])
        if QMessageBox.question(self,'确认原仓资料范围',text,QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.Cancel,QMessageBox.StandardButton.Cancel)==QMessageBox.StandardButton.Yes:self.entry.start('hub_reuse',{'run':rid},lambda _:self.note.setText('已按原观测日期补算大仓；在大仓子页查询'))
    def schedule(self):
        self.host.timed_workbench.open_schedules()
    def export(self):
        from stockout_hub_export_ui import show
        show(self)
