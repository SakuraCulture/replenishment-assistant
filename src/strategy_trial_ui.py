"""Strategy decisions. Rule checking, stock estimate, and explicit store comparison have different lifetimes."""
from time import monotonic
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QDialog,QVBoxLayout,QTabWidget

from configuration_ui import fit_dialog
from daily_desk import row,Brief
from strategy_tables import Table,PageBar,title,summary,analysis_table,fmt,breakdown
from ui_controls import button


class TrialView:
    def init_trial(self):
        self.validated=None
        self.subset_trial=None
        h=self.owner.host
        if not hasattr(h,'_strategy_measurements'):
            from PySide6.QtWidgets import QApplication
            h._strategy_measurements={}
            registry=h._strategy_measurements
            def pause_all():
                for task in list(registry.values()):
                    task.pause.set()
            QApplication.instance().aboutToQuit.connect(pause_all)
        self.running=h._strategy_measurements
        for uid,t in tuple(self.running.items()):
            if t.finished.is_set() and not t.attached:
                self.running.pop(uid,None)
        self.trial=None
        self.trial_history=[]
        self.trial_active=False
        self.trial_count=None
        self.rules_available.connect(self.show_rules)
        self.trial_timer=QTimer(self)
        self.trial_timer.setInterval(220)
        self.trial_timer.timeout.connect(self.trial_status)
        self.measure=button('精确测算采购影响',self.calculate_trial)
        self.measure.setToolTip('仅按当前核对日比较整店自动建议。不会保存策略、改变签发或下单。')
        self.trial_stop=button('暂停测算',self.pause_trial)
        self.trial_stop.hide()
        self.sources=button('资料与进度',self.show_sources)
        self.save_draft=button('保存草稿',self.flush_draft)
        for control in (self.sources,self.measure,self.trial_stop,self.save_draft):
            self.scope_bar.addWidget(control)

    def flush_draft(self):
        if self.ensure_written():
            self.problem('草稿已保存。返回管理后可从「未完成作业」接续，尚未生效。')

    def clear_trial(self,*,detach=False):
        self.validated=None
        self.subset_trial=None
        if self.trial_active:
            if not detach:
                self.trial.cancel.set()
            self.trial.detach()
        self.trial=None
        self.trial_active=False
        self.trial_timer.stop()
        self.trial_stop.hide()

    def show_rules(self,serial,report):
        if (self.closed or self.busy or self.worker.serial!=serial or self.review is not None or
            report['key']!=(self.j.uid,self.j.rev)):
            return
        self.validated=report
        self.buttons()
        if report['issues']:
            self.fin.update_text(f"配置待修正 {len(report['issues'])} 行，其他店品继续测算库存")
        else:
            self.fin.update_text('配置已核对，可仅保存规则。正在测算库存保障…')

    def calculate_trial(self,selected=False):
        if self.busy or self.resolving or self.trial_active or self.closed:
            return
        if self.j.day!=__import__('work_repository').today():
            return self.problem('业务日期已变化，请重新核对再精算。')
        keys=self.changes()
        if selected:
            keys=keys & self.marked
            if not keys or self.j.source:
                return self.problem('请先勾选待改行。导入表保留整表核对。')
        keys=tuple(sorted(keys))
        if not keys or not (self.review or self.validated):
            return self.problem('请先设置数量，等待配置核对完成。')
        self.start_trial(keys)

    def start_trial(self,keys):
        from strategy_trial_queue import Trial
        args=self.build_args(self.j.snapshot(),keys)
        ready=self.review
        if not ready or ready.get('view_only') or ready['keys']!=keys or ready['stamp']!=args[8]:
            ready=None
        current=self.running.get(self.j.uid)
        if current and not current.finished.is_set() and not current.cancel.is_set():
            return self.follow(current)
        task=Trial(args,ready)
        self.running[self.j.uid]=task
        self.follow(task)
        task.launch()

    def follow(self,task):
        if not task.attach():
            self.running.pop(self.j.uid,None)
            return self.recheck()
        self.trial=task
        self.trial_active=True
        self.trial_started=task.started
        self.trial_stop.setVisible(not task.pause.is_set())
        self.measure.setEnabled(False)
        self.trial_status()
        if self.trial_active:
            self.trial_timer.start()

    def trial_status(self):
        if not self.trial_active or self.closed:
            return
        task=self.trial
        if task.finished.is_set():
            if self.busy:
                return
            if self.running.get(self.j.uid) is task:
                del self.running[self.j.uid]
            self.trial_history=task.timeline
            if task.cancel.is_set() or task.rev!=self.j.rev:
                self.clear_trial()
                self.buttons()
                return
            return self.trial_finished(task.answer,task.error)
        stats=task.stats
        elapsed=int(monotonic()-task.started)
        detail='核对范围与整店依据'
        if stats:
            c=stats['counts']
            other=sum(c.get(k,0) for k in ('failed','missing','incomplete'))
            detail=(f"完成 {stats['done']}/{stats['total']} 店，含复用 {c.get('reused',0)} · "
                    f"在算 {c.get('running',0)} · 排队 {c.get('queued',0)} · 待核 {other}")
            if elapsed>=3:
                detail+=f" · 最近进展 {int(stats['idle'])} 秒前"
            completed=c.get('computed',0)
            left=c.get('queued',0)+c.get('running',0)
            if stats['wait']:
                detail+=' · '+stats['wait']
            if not task.pause.is_set() and elapsed>=3:
                if not stats['wait'] and completed>=4 and left and stats['elapsed']>0:
                    detail+=f" · 按本轮速度预计还需约 {max(1,round(stats['elapsed']*left/completed))} 秒"
                elif left:
                    detail+=' · 1 秒内再查'
                else:
                    detail+=' · 正在核对汇总'
        elif elapsed>=3:
            detail+=' · 等待核对结果，1 秒内再查'
        if task.pause.is_set():
            detail='暂停收尾 · '+detail
        self.fin.update_text(f'精算 · {detail} · 已用 {elapsed} 秒 · 可返回管理，保持软件运行')

    def pause_trial(self):
        if self.trial_active:
            self.trial.pause.set()
            self.trial_stop.hide()
            self.trial_status()

    def reconnect_trial(self):
        task=self.running.get(self.j.uid)
        if task and not task.cancel.is_set() and not self.trial_active:
            if task.rev==self.j.rev:
                self.follow(task)
            else:
                task.cancel.set()
        prior=(self.review or {}).get('prior') or {}
        paused=prior.get('paused') or prior.get('state') in ('paused','pausing','running')
        self.measure.setText('继续精算剩余门店' if paused and not self.trial_active else '精确测算采购影响')
        if paused and not self.trial_active and self.review:
            self.fin.update_text('未完成 · 已重验 '+str(len(self.review['complete']))+' 店 · 点继续精算剩余门店，未自动保存策略')

    def trial_finished(self,answer,error):
        if self.closed:
            return
        self.trial_active=False
        self.trial_stop.hide()
        self.trial_timer.stop()
        self.trial=None
        self.buttons()
        if error:
            self.problem('精算未完成，配置核对和库存结果保留。'+error)
            self.fin.update_text('精算失败，可从原草稿重试')
            return
        from strategy_analysis import stamp
        if answer['key']!=(self.j.uid,self.j.rev) or answer['stamp']!=stamp(self.owner.host,self.catalog,self.j.day):
            return self.invalidate(persist=False)
        if answer['keys']!=tuple(sorted(self.changes())):
            self.subset_trial=answer
            self.fin.update_text(f"仅勾选 {len(answer['keys'])} 行 · "+summary(answer)+' · 点资料与进度查看明细')
            self.problem('表格仍展示全部方案。只有提交同一勾选范围时引用本次精算。')
            return
        self.worker.stop()
        self.validated=answer
        self.on_review(answer,'')

    def show_sources(self):
        r=self.subset_trial or self.review or self.validated
        if not r:
            return self.problem('选定门店和商品，核对后在这里查看资料和精算进度。')
        view=QDialog(self)
        view.setWindowTitle('资料与进度 · 只读核对')
        view.setObjectName('strategyTrialSources')
        v=QVBoxLayout(view)
        v.addWidget(Brief(('仅勾选范围' if r is self.subset_trial else '全局待改')+f" {len(r['keys'])} 行 · "+summary(r)))
        if breakdown(r):
            v.addWidget(Brief(breakdown(r)))
        tabs=QTabWidget()
        v.addWidget(tabs,1)
        table=Table(view)
        tabs.addTab(table,'门店依据')
        def values(s):
            c=r['coverage'].get(s,{})
            return (title(self.owner.stores,s),s,c.get('source'),c.get('date'),len(r['pairs'][s]),
                    c.get('known'),c.get('missing'),'已完成' if s in r['complete'] else r['model_errors'].get(s) or
                    ('先修正本店配置' if s in r['blocked'] else c.get('reason') or '尚未精算'))
        def present(s):
            a=values(s)
            item=r.get('audit',{}).get(s,{})
            txt={'double':'原拟各算一次','proposal':'复用原基准','revalue':'重估金额','reused':'复用已核结果'}.get(item.get('mode'),'')
            if self.trial_active:
                live=self.trial.stats
                state=live.get('states',{}).get(s)
                a=(*a[:-1],{'queued':'等待派发','running':'正在测算','computed':'新算完成','reused':'复用完成'
                          }.get(state,live.get('reasons',{}).get(s,a[-1])))
            return (*a,txt,item.get('rows'))
        table.show_rows(('门店','门店编码','来源','业务日','涉及组数','有库存','库存待核','精算状态与下一步','计算依据','整店行数'),r['pairs'],present)
        if self.trial_active:
            status=Brief(self.fin.original)
            v.insertWidget(0,status)
            timer=QTimer(view)
            def update_progress():
                nonlocal r
                if not self.trial_active:
                    timer.stop()
                    r=self.subset_trial or self.review or r
                    status.update_text('本轮已结束，返回配置查看汇总或继续剩余门店')
                else:
                    status.update_text(self.fin.original)
                if table.rows.rowCount():
                    table.rows.dataChanged.emit(table.rows.index(0,7),table.rows.index(table.rows.rowCount()-1,9))
            timer.timeout.connect(update_progress)
            timer.start(450)
        for mode,name in enumerate(('按门店','按商品','店品明细')):
            t=Table(view)
            tabs.addTab(t,name)
            analysis_table(t,r,mode,self.owner.stores,self.catalog)
        v.addWidget(PageBar(tabs))
        v.addLayout(row(None,button('返回配置',view.accept)))
        fit_dialog(view,1250,680)
        view.exec()
        view.deleteLater()
