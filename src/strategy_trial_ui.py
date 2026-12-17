"""Strategy decisions. Rule checking, stock estimate, and explicit store comparison have different lifetimes."""
from time import monotonic
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QDialog,QVBoxLayout,QTabWidget

from configuration_ui import fit_dialog
from daily_desk import row,Brief
from product_catalog_tasks import LatestRead
from strategy_tables import Table,PageBar,title,summary,analysis_table,fmt
from ui_controls import button


class TrialView:
    def init_trial(self):
        self.validated=None
        self.subset_trial=None
        self.trial=LatestRead(self)
        self.trial.ready.connect(self.trial_finished)
        self.trial_active=False
        self.trial_count=None
        self.rules_available.connect(self.show_rules)
        self.trial_updates.connect(self.update_trial)
        self.trial_timer=QTimer(self)
        self.trial_timer.setInterval(1000)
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

    def clear_trial(self):
        self.validated=None
        self.subset_trial=None
        self.trial.stop()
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
        from strategy_analysis import run_review
        args=self.build_args(self.j.snapshot(),keys)
        self.trial_active=True
        self.trial_started=monotonic()
        self.trial_count=None
        self.trial_stop.show()
        self.measure.setEnabled(False)
        self.trial_status()
        self.trial_timer.start()
        signal=self.trial_updates
        serial=self.trial.serial+1
        def work(cancel):
            def progress(i,total):
                if not cancel.is_set():
                    signal.emit(serial,(i,total))
            return run_review(*args,cancel,progress=progress,exact=True)
        self.trial.submit(work)

    def update_trial(self,serial,info):
        if not self.closed and self.trial_active and serial==self.trial.serial:
            self.trial_count=info
            self.trial_status()

    def trial_status(self):
        if self.trial_active:
            detail='核验范围与输入' if not self.trial_count else '核对第 %d / %d 店'%self.trial_count
            self.fin.update_text(f'精算中 · {detail} · 已用 {int(monotonic()-self.trial_started)} 秒 · 可继续编辑，返回管理将暂停')

    def pause_trial(self):
        self.trial.stop()
        self.trial_timer.stop()
        self.trial_active=False
        self.trial_stop.hide()
        self.buttons()
        self.fin.update_text('已暂停，草稿保持不变。点精确测算继续。')

    def trial_finished(self,answer,error):
        if self.closed:
            return
        if self.busy:
            serial=self.trial.serial
            QTimer.singleShot(100,self,lambda:self.trial_finished(answer,error) if serial==self.trial.serial else None)
            return
        self.trial_active=False
        self.trial_stop.hide()
        self.trial_timer.stop()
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
        tabs=QTabWidget()
        v.addWidget(tabs,1)
        table=Table(view)
        tabs.addTab(table,'门店依据')
        def values(s):
            c=r['coverage'].get(s,{})
            return (title(self.owner.stores,s),s,c.get('source'),c.get('date'),len(r['pairs'][s]),
                    c.get('known'),c.get('missing'),'已完成' if s in r['complete'] else r['model_errors'].get(s) or
                    ('先修正本店配置' if s in r['blocked'] else c.get('reason') or '尚未精算'))
        table.show_rows(('门店','门店编码','来源','业务日','涉及组数','有库存','库存待核','精算状态与下一步'),r['pairs'],values)
        for mode,name in enumerate(('按门店','按商品','店品明细')):
            t=Table(view)
            tabs.addTab(t,name)
            analysis_table(t,r,mode,self.owner.stores,self.catalog)
        v.addWidget(PageBar(tabs))
        v.addLayout(row(None,button('返回配置',view.accept)))
        fit_dialog(view,1250,680)
        view.exec()
        view.deleteLater()
