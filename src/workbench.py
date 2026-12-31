"""Persistent workbench: complete store parameters and one confirmed daily record."""
import copy,hashlib,json
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout,QMessageBox,QDialog,QVBoxLayout,QTableWidget,QTableWidgetItem,QLineEdit,QHeaderView,QPushButton
from ui_controls import label,button
from batch_app import BatchWindow
from parameter_ui import ParameterUi
import engine,parameter_schema as schema,work_repository as wr,store_defaults
from version_info import MODEL_VERSION,VERSION

class Workbench(ParameterUi,BatchWindow):
    def __init__(self):
        self._hydrating=True;self._restoring=False;self.readonly=False;self.job_dirty=False;self.job_day=wr.today();self.saved_time='';self.store_presets={};self.explicit_defaults=True;self.export_log=[];self._discard_close=False;self._store_parameter_origins={}
        self.active_plan=None;self._mapping_error=''
        super().__init__();self.work_repository=wr.Repository(self.repository.folder)
        from operating_data.bootstrap import initialize
        initialize(self.work_repository.path.parent)
        from replenishment_plan_ui import open_library
        row=QHBoxLayout();self.plan_btn=button('选择补货计划',lambda:open_library(self,True));row.addWidget(self.plan_btn);row.addWidget(button('维护补货计划',lambda:open_library(self)));self.plan_note=label('未采用补货计划；可直接导入本次文件。','muted');row.addWidget(self.plan_note,1);self.import_page.layout().insertLayout(0,row)
        row=QHBoxLayout();self.job_label=label('','muted');row.addWidget(self.job_label,1)
        self.history_btn=button('作业记录',self.history);row.addWidget(self.history_btn)
        self.new_job_btn=button('新建今日草稿',self.new_job);row.addWidget(self.new_job_btn)
        self.end_batch_btn=button('结束本批并新建',self.end_batch);row.addWidget(self.end_batch_btn)
        self.presets_btn=button('管理参数方案',self.open_preset_library);row.addWidget(self.presets_btn)
        self.save_job_btn=button('保存作业',self.save_current,True);row.addWidget(self.save_job_btn)
        self.work_header.layout().removeWidget(self.version_btn);row.addWidget(self.version_btn);self.work_header.hide()
        self.centralWidget().layout().insertLayout(1,row)
        row=QHBoxLayout();self.defaults_btn=button('保存主从仓与参数为门店默认',self.save_default_dialog);row.addWidget(self.defaults_btn);self.fresh_btn=button('换用最新资料并重新检查',self.use_current_data);row.addWidget(self.fresh_btn);row.addStretch();self.store_advanced_layout.addLayout(row)
        row=QHBoxLayout();self.parameter_import_btn=button('批量导入门店参数',self.import_store_parameters);self.parameter_export_btn=button('导出勾选门店本次参数',self.export_store_parameters);row.addWidget(self.parameter_import_btn);row.addWidget(self.parameter_export_btn);row.addStretch();self.store_advanced_layout.addLayout(row)
        quick=QHBoxLayout()
        quick.addWidget(button('批量设置开关 / 预算 / 供货仓',lambda:__import__('parameter_quick_ui').open_quick(self,self,self.selected_codes(),'current')))
        quick.addWidget(button('应用参数方案到本次',lambda:__import__('parameter_preset_ui').choose_preset(self,self,self.selected_codes()),True))
        quick.addWidget(button('编辑所选门店补货参数',lambda:self.edit_parameters(self.selected_codes())))
        quick.addStretch();self.store_page.layout().insertLayout(2,quick)
        self.policy_btn=button('批量调整补货策略',lambda:self.edit_restock_policy());row.insertWidget(0,self.policy_btn)
        from parameter_maintenance_ui import edit_stores
        row.addWidget(button('设置所选门店补货参数',lambda:self.edit_parameters(self.selected_codes())))
        row.addWidget(button('设置所选门店通用参数',lambda:edit_stores(self,self,self.selected_codes(),'common','current')))
        self.exception.hide();self.nav[1].setText('② 门店与参数')
        self._hydrating=False;self.update_controls()
        if any(r['day']==wr.today() for r in self.work_repository.list_jobs()):self.status.setText('今天已有保存的作业，可从“作业记录”继续；新建内容不会自动覆盖。')
    def touch(self):
        if not self._hydrating and not self.readonly:
            self.job_dirty=True;self.refresh_job_label()
    def refresh_tables(self):
        super().refresh_tables()
        plan=getattr(self,'active_plan',None)
        if plan and hasattr(self,'overview_note'):
            missing=[i['name'] for i in plan['stores'] if i['code'] not in self.states]
            if missing:self.overview_note.setText(self.overview_note.text().replace('全部门店结果就绪。','已载入门店结果就绪。')+' 计划尚缺 '+str(len(missing))+' 店文件：'+'、'.join(missing)+'；未计入本次金额。')
    def refresh_job_label(self):
        if not hasattr(self,'job_label'):return
        state='历史记录 · 只读' if self.readonly else '有未保存变更' if self.job_dirty else '已保存 '+self.saved_time if self.saved_time else '未保存'
        self.job_label.setText(self.job_day+' · '+state+(' · 已跨天' if self.job_day!=wr.today() and not self.readonly else ''))
    def update_controls(self):
        super().update_controls()
        if not hasattr(self,'save_job_btn'):return
        busy=self.worker is not None
        self.plan_btn.setEnabled(not busy and not self.readonly)
        for b in [self.new_job_btn,self.history_btn,self.presets_btn]:b.setEnabled(not busy)
        self.save_job_btn.setEnabled(not busy and not self.readonly and bool(self.sales.paths or self.loaded));self.defaults_btn.setEnabled(not busy and not self.readonly and bool(self.store_widgets));self.fresh_btn.setEnabled(not busy and not self.readonly and bool(self.loaded))
        if self.readonly:
            self.import_page.setEnabled(False);self.store_page.setEnabled(False);self.calculate_btn.setEnabled(False);self.retry_btn.setEnabled(False)
        self.refresh_job_label()
        if hasattr(self,'parameter_import_btn'):
            self.policy_btn.setEnabled(not busy and not self.readonly and bool(self.store_widgets))
            self.parameter_import_btn.setEnabled(not busy and not self.readonly and bool(self.store_widgets))
            self.parameter_export_btn.setEnabled(not busy and bool(self.store_widgets))
    def import_store_parameters(self):
        from store_parameter_ui import import_parameters
        import_parameters(self,self,'current')
    def edit_restock_policy(self,codes=None,*,post=False):
        from restock_policy_ui import open_policy
        open_policy(self,self,codes if codes is not None else self.selected_codes(),post=post)
    def export_store_parameters(self):
        from store_parameter_ui import export_parameters
        export_parameters(self,self,self.selected_codes(),current=True)
    def populate_stores(self):
        super().populate_stores()
        if not hasattr(self,'work_repository'):return
        previous=self._hydrating;self._hydrating=True;self.initializing=True
        try:
            saved={} if self._restoring else self.work_repository.stores();self.saved_store_defaults=saved
            removed=set() if self._restoring else self.work_repository.removed_store_config_codes()
            import parameter_maintenance as pm
            mapping=None if self._restoring else pm.mapping_snapshot(self.work_repository.path)
            self._mapping_error='各店旧分类映射不同，请到补货策略中心的全局规则核对后应用本次。' if mapping and mapping['conflict'] else ''
            for s in self.store_widgets:
                if s in saved:
                    p=copy.deepcopy(saved[s]['preset']);schema.validate(p['config']);self.store_presets[s]=p;self.overrides[s]=copy.deepcopy(p['config']['warehouses']);self.set_store_ui(s,saved[s]['ui'])
                elif s in removed:
                    # Old standalone budget/route JSON is compatibility history,
                    # not a source for resurrecting an explicitly deleted row.
                    ui=self.store_ui(s);ui.update(primary=None,secondary=None,mode=0,amount='');self.set_store_ui(s,ui)
                if mapping and not mapping['conflict']:
                    try:self.store_presets[s]=pm.bind(self.preset_for(s),mapping)
                    except ValueError as exc:self._mapping_error=str(exc)
                self.refresh_parameter_label(s)
            self._store_parameter_origins={} if self._restoring else {s:self.current_parameter_record(s) for s in self.store_widgets}
        finally:self.initializing=False;self._hydrating=previous
        self.selection_changed()
    def loaded_ok(self,loaded):
        existing={s:self.current_parameter_record(s) for s in self.store_widgets}
        if self.active_plan:
            from replenishment_plans import ordered
            loaded={**loaded,'stores':ordered(loaded['stores'],self.active_plan)}
        origins=self._store_parameter_origins
        previous_defaults=getattr(self,'saved_store_defaults',{})
        previously_blocked=(self.loaded or {}).get('blocked',{})
        for s,record in existing.items():
            if previously_blocked.get(s) and not loaded['blocked'].get(s):record['ui']['selected']=True
        self.store_presets={};super().loaded_ok(loaded)
        pending=getattr(self,'pending_copy',None)
        if pending:
            # Explicit "use this job's configuration" remains a snapshot choice.
            self.active_plan=copy.deepcopy(pending.get('active_plan'))
            existing={s:{'preset':p,'ui':pending['store_ui'][s]} for s,p in pending['store_presets'].items()};origins={}
        if existing:
            self._hydrating=True;self.initializing=True
            try:
                for s in self.store_widgets:
                    if s in existing:
                        value=store_defaults.reload_record(existing[s],origins.get(s),previous_defaults.get(s),self.current_parameter_record(s))
                        p=value['preset'];schema.validate(p['config']);self.store_presets[s]=p;self.overrides[s]=copy.deepcopy(p['config']['warehouses']);self.set_store_ui(s,value['ui']);self.refresh_parameter_label(s)
                        if s not in origins:self._store_parameter_origins.pop(s,None)
            finally:self.initializing=False;self._hydrating=False
            self.pending_copy=None;self.selection_changed()
        if self.active_plan:
            import replenishment_plans as plans
            self.initializing=True
            try:plans.install(self,set(existing));plans.refresh(self)
            finally:self.initializing=False
            self.selection_changed()
        saved=getattr(self,'saved_store_defaults',{})
        inherited=sum(store_defaults.matches(saved.get(s),self.preset_for(s),self.config_for(s),self.store_ui(s)) for s in self.store_widgets)
        missing=sum(not store_defaults.has_parameters(saved.get(s)) for s in self.store_widgets)
        self.import_note.setText(self.import_note.text()+f' 参数：{inherited} 店采用已保存默认；{len(self.store_widgets)-inherited-missing} 店保留本次调整/快照；{missing} 店尚无门店默认。可在“查看生效参数”核对。')
        self.touch()
    def current_parameter_record(self,s):
        p=self.preset_for(s);p['config']=self.config_for(s)
        return {'preset':p,'ui':self.store_ui(s)}
    def selected_settings(self,s):
        if self._mapping_error:raise ValueError(self._mapping_error)
        result=super().selected_settings(s);c=self.config_for(s);schema.validate(c)
        import admission
        from workbench_actions import parameter_settings
        return parameter_settings(result,c,self.preset_for(s),admission.snapshot(self.work_repository.path,s))
    def store_ui(self,s):
        w=self.store_widgets[s]
        return {'mode':w['mode'].currentIndex(),'amount':w['amount'].text(),'primary':w['primary'].currentData(),'secondary':w['secondary'].currentData(),'selected':w['check'].isChecked()}
    def set_store_ui(self,s,data):
        w=self.store_widgets[s];w['mode'].setCurrentIndex(data.get('mode',0));w['amount'].setText(data.get('amount',''));w['amount'].setEnabled(w['mode'].currentIndex()==2);w['check'].setChecked(bool(data.get('selected',True)) and not self.loaded['blocked'].get(s))
        for key in ['primary','secondary']:w[key].setCurrentIndex(max(0,w[key].findData(data.get(key))))
    def selection_changed(self,*args,**kwargs):
        super().selection_changed(*args,**kwargs)
        if not self.initializing:self.touch()
    def invalidate(self,codes):
        super().invalidate(codes);self.touch()
    def mark_dirty(self,*args):
        if not self.initializing and self.sender() is getattr(self,'exception',None):
            for s in self.store_widgets:
                p=self.preset_for(s);p['config']['exception']=self.exception.isChecked();self.store_presets[s]=p;self.refresh_parameter_label(s)
        super().mark_dirty(*args)
    def task_changed(self,*args):super().task_changed(*args);self.touch()
    def start_calculation(self,codes=None,*,retry=False,background=False):
        if self.readonly:return
        if self._mapping_error:
            if background:
                self.status.setText('请先统一分类映射：'+self._mapping_error)
            else:
                QMessageBox.warning(self,'请先统一分类映射',self._mapping_error)
            return
        super().start_calculation(codes,retry=retry,background=background);self.touch()
    def snapshot(self):
        loaded=None
        if self.loaded:
            loaded={**self.loaded,'intake':{k:v for k,v in self.loaded['intake'].items() if k!='frozen'}}
        resume={}
        if self.loaded and getattr(self,'_calculation_input',None) is self.loaded:
            pending={s:v for s,v in self._calculation_settings.items() if self.states.get(s,{}).get('state') in ('已停止','计算失败','排队中','计算中','等待内存')}
            if pending:
                import resume_rules
                resume={'calculation_resume':resume_rules.pack(
                    pending,self._calculation_profile,self._calculation_prepared,
                    getattr(self,'_calculation_uncertain',set()))}
        if hasattr(self,'automatic_lanes') and self.automatic_lanes.isChecked():
            resume['automatic_lanes']=True
        return {**resume,'deletion_generations':copy.deepcopy(getattr(self,'deletion_generations',{})),'admission_required':True,'active_plan':copy.deepcopy(self.active_plan),'schema':1,'day':self.job_day,'app_version':VERSION,'model_version':MODEL_VERSION,'loaded':loaded,'states':self.states,'results':self.results,'catalogs':self.catalogs,'profile':self.profile,'input_dirty':self.input_dirty,'store_presets':{s:self.preset_for(s) for s in self.store_widgets},'overrides':self.overrides,'default_by_store':self.default_by_store,'store_ui':{s:self.store_ui(s) for s in self.store_widgets},'sales':self.sales.paths,'products':self.products.path,'legacy':self.master_legacy.isChecked(),'concurrency':self.concurrency.value(),'exception':self.exception.isChecked(),'export_log':self.export_log,'pending_copy':getattr(self,'pending_copy',None)}
    def confirm_overwrite(self,old,new):
        a=old['summary'];b=wr.summary(new);oldstores=a['stores'];newstores=b['stores']
        removed=set(oldstores)-set(newstores);added=set(newstores)-set(oldstores);lost=[s for s in oldstores.keys()&newstores.keys() if oldstores[s]['state']=='已完成' and newstores[s]['state']!='已完成']
        box=__import__('readable_ui').ReviewDialog(self);box.setObjectName('dailyOverwrite');box.setWindowTitle('覆盖 '+new['day']+' 的作业记录？')
        box.setText('每天只保留一份作业。本次将替换该日整份记录；已导出的Excel不受影响。')
        money=lambda x:'暂无有效金额' if x is None else f'¥{x:,.2f}'
        information = (
            f"原保存：{old['saved']}\n"
            f"原记录：{len(oldstores)}家 / 完成{a['completed']}家 / {money(a['amount'])}\n"
            f"本次保存：{wr.now()}\n"
            f"本次：{len(newstores)}家 / 完成{b['completed']}家 / {money(b['amount'])}\n"
            f"新增{len(added)}家，减少{len(removed)}家，完成变失效{len(lost)}家。展开详情核对名单、状态和版本。"
        )
        if removed or lost:
            removed_names = '、'.join(f"{oldstores[s]['name']}({s})" for s in sorted(removed)[:8])
            lost_names = '、'.join(f"{oldstores[s]['name']}({s})" for s in lost[:8])
            information += (
                f"\n减少门店：{removed_names or '无'}"
                f"\n完成变失效：{lost_names or '无'}"
                "\n超过8家时完整名单见详情。"
            )
        box.setInformativeText(information)
        previous=old['payload'];changed=[s for s in oldstores.keys()&newstores.keys() if wr.dumps(previous.get('store_presets',{}).get(s))!=wr.dumps(new.get('store_presets',{}).get(s)) or previous.get('store_ui',{}).get(s)!=new.get('store_ui',{}).get(s)]
        def versions(payload):return {'输入':(payload.get('loaded') or {}).get('hashes',{}),'仓资料':{w:c.get('revision') for w,c in payload.get('catalogs',{}).items()},'必卖':(payload.get('profile') or {}).get('revision')}
        details={'减少门店':[s+' '+oldstores[s]['name'] for s in sorted(removed)],'新增门店':[s+' '+newstores[s]['name'] for s in sorted(added)],'原已完成现失效':lost,'设置变化门店':changed,'原门店状态':oldstores,'新门店状态':newstores,'原数据版本':versions(previous),'新数据版本':versions(new)}
        __import__('readable_ui').review_table(box,['核对项目','当时值','单位','说明'],__import__('business_presenter').flat_rows(details));cancel=box.addButton('取消',QMessageBox.ButtonRole.RejectRole);accept=box.addButton('覆盖当天记录',QMessageBox.ButtonRole.AcceptRole);box.setDefaultButton(cancel);box.setEscapeButton(cancel)
        for b in box.findChildren(QPushButton):
            if b not in [cancel,accept]:b.setText('查看差异明细')
        box.exec();return box.clickedButton() is accept
    def save_current(self):
        if self.worker or self.readonly:return False
        if self.job_day!=wr.today():
            box=QMessageBox(self);box.setWindowTitle('当前作业已跨天');box.setText('作业日期 '+self.job_day+'；今天 '+wr.today()+'。转为今日不会刷新旧输入数据，请核对来源时间。');cancel=box.addButton('取消',QMessageBox.ButtonRole.RejectRole);old_btn=box.addButton('保存原日期草稿',QMessageBox.ButtonRole.AcceptRole);new_btn=box.addButton('转为今日草稿',QMessageBox.ButtonRole.ActionRole);box.setDefaultButton(cancel);box.exec()
            if box.clickedButton() is cancel:return False
            if box.clickedButton() is new_btn:self.job_day=wr.today();self.touch()
            elif box.clickedButton() is not old_btn:return False
        from ui_work_io import Session,request
        from runtime_support import Cancelled
        try:
            payload=self.snapshot()
            with Session(self.work_repository.path) as session:
                prepared=request(self,session,'prepare_save',payload);old=prepared['old']
                if prepared['same']:
                    self.saved_time=old['saved'];self.job_dirty=False;self.refresh_job_label();self.status.setText('已是最新记录，无需覆盖。');return True
                if old and not self.confirm_overwrite(old,payload):return False
                saved=request(self,session,'save',None)
        except Cancelled:self.status.setText('已取消保存，原记录保留。');return False
        except Exception as exc:self.failed('作业未完成保存，请在作业记录核对状态：'+str(exc));return False
        self.__dict__.pop('_manual_calculation',None)
        self.saved_time=saved['saved'];self.job_dirty=False;self.refresh_job_label();self.status.setText('已保存 '+self.job_day+' 的完整作业。');return True
    def leave_current(self,next_action='继续当前操作'):
        if not self.job_dirty:return True
        box=QMessageBox(self);box.setWindowTitle('有未保存的作业变更');box.setText('保存门店默认不等于保存作业。是否保存当前作业后继续？');save=box.addButton('保存草稿后'+next_action,QMessageBox.ButtonRole.AcceptRole);discard=box.addButton('放弃本次变更',QMessageBox.ButtonRole.DestructiveRole);cancel=box.addButton('取消',QMessageBox.ButtonRole.RejectRole);box.setDefaultButton(cancel);box.exec()
        return self.save_current() if box.clickedButton() is save else box.clickedButton() is discard
    def new_job(self):
        if self.worker or not self.leave_current('新建今日草稿'):return
        self.reset_job()
    def end_batch(self):
        from interaction_ui import confirm
        if not confirm(self,'结束当前执行批次','已签发的单据保留。停止剩余任务，等待当前安全阶段退出，然后可保存当前草稿并新建；新建不会自动覆盖今日草稿或正常单。'):return
        if self.worker:self._new_after_stop=True;self.cancel_work()
        else:self.new_job()
    def reset_job(self):
        self._hydrating=True;self.initializing=True
        self.active_plan=None
        self.saved_job_model_version=None
        self._store_parameter_origins={}
        self.scheduled_source_run=None
        if hasattr(self,'automatic_lanes'):
            self.automatic_lanes.setChecked(True)
        self.reset_calculation_snapshot()
        try:
            self.deletion_generations={};self.readonly=False;self.job_day=wr.today();self.saved_time='';self.loaded=None;self.results={};self.states={};self.store_widgets={};self.store_presets={};self.overrides={};self.default_by_store={};self.run_codes=[];self.current_store=None;self.result=None;self.input_dirty=True;self.dirty=True;self.export_log=[];self.pending_copy=None
            self.sales.paths=[];self.sales.refresh();self.catalogs=self.catalog_repository.catalogs();self.refresh_catalog_labels();self.refresh_current_priority();self.store_table.setRowCount(0);self.file_report.setRowCount(0);self.refresh_tables();self.navigate(0)
        finally:self.initializing=False;self._hydrating=False;self.job_dirty=False;self.update_controls()
        __import__('replenishment_plans').refresh(self)
    def restore_job(self,record,owned=False):
        # UI reader transfers an exclusively owned tree; external callers retain copy semantics.
        clone=(lambda value:value) if owned else copy.deepcopy
        p=record['payload']
        import deletion_barrier
        from contextlib import closing
        with closing(self.work_repository.connect()) as db:deletion_barrier.validate(db,deletion_barrier.basis(p))
        self.deletion_generations=copy.deepcopy(p.get('deletion_generations',{}))
        if p.get('schema')!=1:raise ValueError('不支持的作业格式')
        self.reset_calculation_snapshot()
        self.scheduled_source_run=p.get('scheduled_run')
        self._review_amounts_cache={};self._risk_counts={}
        self.active_plan=clone(p.get('active_plan'))
        self._hydrating=True;self._restoring=True;self.initializing=True
        try:
            self.saved_job_model_version=p.get('model_version')
            self.job_day=record['day'];self.saved_time=record['saved'];self.readonly=self.job_day!=wr.today() or self.saved_job_model_version!=MODEL_VERSION
            self.pending_copy=clone(p.get('pending_copy'))
            self.loaded=clone(p['loaded']);self.catalogs=clone(p['catalogs']);self.profile=clone(p['profile']);self.store_presets=clone(p['store_presets']);self.overrides=clone(p['overrides']);self.default_by_store=clone(p['default_by_store']);self.states=clone(p['states']);self.results=clone(p['results']);self.input_dirty=p['input_dirty'];self.export_log=clone(p.get('export_log',[]));self.run_codes=[];self.current_store=None;self.result=None;self.dirty=True
            if self.loaded:self.loaded['intake']['frozen']=True
            resume=p.get('calculation_resume')
            if self.loaded and resume and not self.readonly:
                import resume_rules
                self._calculation_prepared,self._calculation_uncertain=resume_rules.restore(resume,self.states)
                self._calculation_input=self.loaded;self._calculation_profile=clone(resume['profile'])
                self._calculation_settings=clone(resume['settings']);self.run_codes=list(self._calculation_settings)
                for store in self.run_codes:
                    if self.states[store]['state'] not in ('已停止','计算失败'):
                        self.states[store].update(state='已停止',error='可按原计算输入继续')
            if hasattr(self,'automatic_lanes'):
                self.automatic_lanes.setChecked(p.get('automatic_lanes') is True and p['concurrency']==4)
            self.sales.paths=list(p['sales']);self.sales.refresh();self.products.path=p['products'];self.products.filename.setText(p['products'] or '尚未选择');self.master_legacy.setChecked(p['legacy']);self.concurrency.setValue(p['concurrency']);self.exception.setChecked(p['exception']);self.refresh_catalog_labels();self.refresh_profile_label()
            if self.loaded:
                self.populate_stores();self.initializing=True
                for s,ui in p['store_ui'].items():self.set_store_ui(s,ui)
            else:self.store_widgets={};self.store_table.setRowCount(0)
            self.set_rows([],False)
            from store_apply import show_reports
            show_reports(self)
            self.import_note.setText('已恢复当时数据快照。下表为原件读取记录，可单独补充门店资料。')
            self.refresh_tables();self.navigate(3 if self.states else 0)
        finally:self.initializing=False;self._restoring=False;self.selection_changed();self._hydrating=False;self.job_dirty=False;self.update_controls()
        __import__('replenishment_plans').refresh(self)
        self.status.setText('已打开 '+record['day']+(' 历史只读记录。' if self.readonly else '；可继续今日作业，保存更新前仍需确认覆盖。'))
    def reuse_checked_inputs(self,record):
        from contextlib import closing
        import deletion_barrier
        p=record['payload']
        loaded=p.get('loaded')
        if (record['day']!=wr.today() or p.get('schema')!=1 or p.get('input_dirty',True)
                or not loaded or not loaded.get('intake')):
            raise ValueError('请选择当天已检查输入的草稿。')
        with closing(self.work_repository.connect()) as db:
            deletion_barrier.validate(db,deletion_barrier.basis(p))
        self.reset_job()
        self.deletion_generations=dict(p.get('deletion_generations',{}))
        self.sales.paths=list(p['sales']);self.sales.refresh()
        self.products.path=p['products'];self.products.filename.setText(p['products'] or '尚未选择')
        self.master_legacy.setChecked(p['legacy'])
        loaded['intake']['frozen']=True
        self.loaded_ok(loaded)
        self.navigate(1)
        self.status.setText('已载入当天保存的库存、在途和销量。请核对本次门店参数并勾选计算。')
        self.touch()
    def history(self):
        if self.worker:return
        records=self.work_repository.list_jobs();dialog=QDialog(self);dialog.setWindowTitle('作业记录 · 每天一份');dialog.resize(1000,650);v=QVBoxLayout(dialog);search=QLineEdit();search.setPlaceholderText('搜索日期、门店名称或编码');v.addWidget(search)
        table=QTableWidget(len(records),5);table.setHorizontalHeaderLabels(['日期','保存时间','门店 / 完成','状态','有效执行金额']);table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows);table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection);table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers);table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch);v.addWidget(table)
        for i,r in enumerate(records):
            s=r['summary'];values=[r['day'],r['saved'],f"{len(s['stores'])} / {s['completed']}",s['phase'],engine.fmt(s['amount'])]
            for j,value in enumerate(values):table.setItem(i,j,QTableWidgetItem(str(value)))
        from joined_filter_ui import table_subset
        def filter_drafts(*_):
            t=search.text().lower()
            dialog.joined.restrict([i for i,r in enumerate(records) if t in (r['day']+json.dumps(r['summary']['stores'],ensure_ascii=False)).lower()])
        dialog.joined=table_subset('workbench.drafts',dialog,v,table,filter_drafts,skip=(),
                                   scope='按草稿查找 · 打开完整作业')
        search.textChanged.connect(filter_drafts)
        if records:table.selectRow(0)
        action={'value':'open'}
        def choose(value):
            if table.currentRow()>=0 and not table.isRowHidden(table.currentRow()):action['value']=value;dialog.accept()
        row=QHBoxLayout();open_btn=button('查看历史草稿（只读）',lambda:choose('open'),True);row.addWidget(open_btn);copy_btn=button('用此配置新建今日草稿',lambda:choose('copy'));row.addWidget(copy_btn)
        recalc_btn=button('用当日缓存重新计算',lambda:choose('recalculate'));row.addWidget(recalc_btn)
        recalc_btn.setToolTip('读取已检查的销售库存输入，按本次门店参数重新计算所选门店')
        delete_btn=button('彻底删除选定草稿',lambda:choose('delete'));delete_btn.setStyleSheet('color:#A52A2A;');row.addWidget(delete_btn)
        def update_open(*_):
            i=table.currentRow();valid=i>=0 and not table.isRowHidden(i);open_btn.setEnabled(valid);copy_btn.setEnabled(valid);editable=valid and records[i]['day']==wr.today() and records[i]['summary'].get('model_version')==MODEL_VERSION;open_btn.setText('继续今日草稿' if editable else '查看历史草稿（只读）');open_btn.setToolTip('当日同模型，可继续编辑' if editable else '历史日期或模型版本不同，仅查看当时快照')
            recalc_btn.setVisible(valid and records[i]['day']==wr.today() and not editable
                                  and not records[i]['summary'].get('input_dirty',True))
        table.itemSelectionChanged.connect(update_open);search.textChanged.connect(update_open);update_open();row.addWidget(button('关闭',dialog.reject));v.addLayout(row)
        if dialog.exec()!=QDialog.DialogCode.Accepted:return
        if action['value']=='delete':
            from data_maintenance_ui import remove_job
            remove_job(self,records[table.currentRow()]);return
        if not self.leave_current():return
        from ui_work_io import read_job
        from runtime_support import Cancelled
        try:record=read_job(self,self.work_repository.path,records[table.currentRow()]['day'],action['value']=='copy')
        except Cancelled:self.status.setText('已取消读取作业。');return
        except Exception as exc:self.failed('作业未打开：'+str(exc));return
        if record is None:self.failed('该作业记录已不存在，请刷新后重试。');return
        if action['value']=='open':self.restore_job(record,owned=True)
        elif action['value']=='recalculate':
            try:self.reuse_checked_inputs(record)
            except (ValueError,wr.Conflict) as exc:self.failed(str(exc))
        else:
            self.reset_job();self.pending_copy=record;self.active_plan=copy.deepcopy(record.get('active_plan'));__import__('replenishment_plans').refresh(self);self.status.setText('已复制所选作业门店配置到本次内存；请导入今天数据。未保存为门店默认。');self.touch()
    def use_current_data(self):
        if self.worker or self.readonly:return
        from priority_list import catalog_profile
        catalogs=self.catalog_repository.catalogs();profile=catalog_profile(catalogs)
        from interaction_ui import confirm
        changes=[wh+'：'+str(self.catalogs.get(wh,{}).get('revision','未导入'))+' → '+str(catalogs.get(wh,{}).get('revision','未导入')) for wh in dict.fromkeys([*self.catalogs,*catalogs])]
        changes.append('必卖清单：'+str((self.profile or {}).get('revision','未导入'))+' → '+str((profile or {}).get('revision','未导入')))
        if not confirm(self,'换用最新资料并重新检查','\n'.join(changes)+'\n本次门店需重新检查/计算；已归档签发快照不变。'):return
        self.catalogs=catalogs;self.profile=profile;self.refresh_catalog_labels();self.refresh_profile_label();self.file_changed();self.start_load()
    def export_ok(self,path):
        if not self.readonly:self.export_log.append({'path':str(path),'time':wr.now()});self.touch()
        super().export_ok(path)
    def closeEvent(self,event):
        pending=getattr(self,'_large_io_dialog',None)
        if pending is not None and not pending._completed:
            self.closing=True;pending.reject();event.ignore();return
        if self.worker:super().closeEvent(event);return
        if self._discard_close or self.leave_current('关闭'):event.accept()
        else:self.closing=False;event.ignore()
