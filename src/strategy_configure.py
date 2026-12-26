"""One business editor, four projections, one frozen review and one authorization."""
from collections import Counter,defaultdict
from functools import partial
from datetime import date
from PySide6.QtCore import QTimer,Qt,QSignalBlocker,Signal
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QWidget,QCheckBox,QInputDialog,QMessageBox,
                               QStackedWidget,QApplication,QTabBar)

from business_ui import run
from configuration_ui import fit_dialog
from daily_desk import Brief,row,menu_button
from product_bounds_ui import edit_value
from product_catalog_picker import Picker
from product_catalog_tasks import LatestRead
from product_strategy_editor import StorePicker
from product_strategy_batch import read_scope,common
from product_strategies import active_range,range_text,pair_version,grouped
from product_strategies_io import COLUMNS
from replenishment_plans import Repository
from strategy_job import (ADD,ADJUST,TEMP,STOP,RESUME,CLEAR,MODES,SIDES,Job,abandon,
                          ADD_MODES,UPSERT,CREATE_ONLY,EDIT_ONLY,LAYER,RESELECT,
                          pair_of,describe,commit)
from strategy_analysis import run_review,stamp,verify_stock,check_scope
from strategy_sources import capture_editor
from strategy_trial_ui import TrialView
from strategy_projection import Projection
from strategy_autosave import Autosave
from strategy_tables import (edit,choice,Table,PageBar,Confirmation,analysis_table,title,product,summary,fmt)
from ui_controls import label,button
from work_repository import today

PATCH_FIELDS=dict(COLUMNS)


def when(parent,ms,action):
    timer=QTimer(parent)
    timer.setSingleShot(True)
    timer.setInterval(ms)
    timer.timeout.connect(action)
    return timer


def verify_fields(job,lo,hi):
    out={}
    for side,txt in zip(SIDES,(lo,hi)):
        if not txt.strip():
            continue
        if job.kind==CLEAR and txt.strip()!='清除':
            raise ValueError('清除限制时只需输入「清除」或选择清除一侧。')
        x=edit_value(txt,'下限' if side=='minimum' else '上限')
        out[side]='清除' if job.source and x is None else x
    if not out:
        raise ValueError('请填一侧数量，留空一侧会保留原值。')
    return out


class Editor(TrialView,Projection,QDialog):
    rules_available=Signal(int,object)
    model_progress=Signal(int,int,int)
    def __init__(self,owner,job):
        super().__init__(owner)
        self.owner,self.j=owner,job
        self.catalog=owner.manager.data
        self.setWindowTitle('商品经营策略 · 策略配置工作台')
        self.setObjectName('strategyConfiguration')
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        self.review=None
        cached=getattr(owner,'last_trial',None)
        self.previous=cached[2] if cached and cached[:2]==(job.uid,job.disk) else {}
        owner.last_trial=None
        self.model_progress.connect(self.show_progress)
        self.filtered=[]
        self.members={}
        self.marked=set(job.marks)
        self.pending_amounts={}
        self.issues={}
        self.issue_sets={}
        self.drill=job.drill
        self.busy=False
        self.closed=False
        self.single_id=None
        self.hint_wait=when(self,120,self.batch_hint)
        self.worker=LatestRead(self)
        self.worker.ready.connect(self.on_review)
        self.delay=when(self,550,self.refresh)
        self.filter_wait=when(self,160,self.change_filter)
        self.resolving=False
        self.resolver=LatestRead(self)
        self.resolver.ready.connect(self.on_scope)
        self.owner.manager.loaded.connect(self.catalog_change)
        self.body=QVBoxLayout(self)
        self.body.setSpacing(6)
        self.head=label('策略配置工作台  /  '+job.kind,'consoleHeading')
        self.head.setWordWrap(False)
        self.who=edit('填写实际经办人')
        self.who.setText(getattr(owner.host,'_strategy_operator',''))
        self.j.operator=self.who.text().strip()
        self.who.setMaxLength(60)
        self.who.setMaximumWidth(185)
        self.day_notice=label('核对日 '+job.day)
        self.body.addLayout(row(self.head,label('作业 '+job.uid[:8]),None,self.day_notice,
                                label('经办人'),self.who))
        self.reason=edit('新建必填经营原因，调整留空沿用')
        self.reason.setMaxLength(200)
        self.name=edit('策略名称（可选）')
        self.name.setMaxLength(100)
        self.start=edit('年-月-日')
        self.end=edit('年-月-日')
        for k in ('reason','name','start','end'):
            control=getattr(self,k)
            control.setText(getattr(job,k))
            control.textChanged.connect(partial(self.common,k))
        self.dates=choice(['沿用原期限' if job.kind==ADJUST else '立即长期','指定起止日','指定开始日长期','仅改截止日'])
        self.dates.setCurrentIndex(job.period if job.period>=0 else (2 if job.end=='长期' else 1 if job.start else 3 if job.end else 0))
        if job.kind==TEMP:
            self.dates.setCurrentIndex(1)
            self.dates.setEnabled(False)
        self.dates.currentIndexChanged.connect(self.change_dates)
        self.start.setMaximumWidth(138)
        self.end.setMaximumWidth(138)
        self.name.setMaximumWidth(210)
        self.period_bar=QWidget()
        l=row(label('经营原因'),self.reason,self.name,self.dates,self.start,self.end)
        l.setStretch(1,2)
        self.period_bar.setLayout(l)
        self.body.addWidget(self.period_bar)
        self.period_bar.setVisible(job.kind in (ADD,ADJUST,TEMP))
        self.date_visibility()
        self.store_btn=button('选门店',self.choose_stores)
        self.product_btn=button('选商品',self.choose_products)
        self.scope_note=Brief()
        for btn in (self.store_btn,self.product_btn):
            btn.setVisible(not job.source)
        self.scope_bar=row(self.store_btn,self.product_btn)
        if job.kind==ADD:
            self.intent=choice(ADD_MODES if job.intent in ADD_MODES else (RESELECT,*ADD_MODES))
            self.intent.setObjectName('strategyIntent')
            self.intent.setCurrentText(job.intent)
            self.intent.currentTextChanged.connect(self.change_intent)
            self.scope_bar.addWidget(self.intent)
            self.intent_note=Brief()
            self.intent_note.setWordWrap(True)
            self.body.addWidget(self.intent_note)
            self.show_intent()
        self.mixed=job.kind==ADJUST and not job.source
        if self.mixed:
            from strategy_adjustment import GROUPS
            self.class_buttons={k:button(k,partial(self.show_group,k)) for k in GROUPS}
            self.body.addLayout(row(*self.class_buttons.values(),button('全部分类',partial(self.show_group,None))))
        self.range_detail=button('核对排除与待核',self.scope_details)
        self.scope_bar.addWidget(self.range_detail)
        self.scope_bar.addWidget(self.scope_note,1)
        self.init_trial()
        self.body.addLayout(self.scope_bar)
        self.auto_note=Brief('已恢复最近自动保存的草稿' if job.disk else '编辑后自动保存草稿 · 未生效')
        self.retry_auto=button('重试自动保存',lambda:self.autosave.launch())
        self.retry_auto.hide()
        self.autosave=Autosave(self)
        self.view=QTabBar()
        self.view.setExpanding(False)
        self.view.setDrawBase(False)
        for t in ('全部配置','按门店汇总','按商品汇总','店品明细'):
            self.view.addTab(t)
        self.view.currentChanged.connect(self.change_view)
        self.adjust=button('调整所选门店',self.adjust_current)
        self.return_summary=button('返回门店资金汇总',self.return_summary_view)
        self.return_all=button('返回全部配置',self.return_full)
        self.coverage_note=Brief('库存保障按售价 · 采购影响按采购价')
        self.body.addLayout(row(self.view,self.adjust,self.return_summary,self.return_all,self.coverage_note))
        self.scale=choice(MODES)
        self.scale.setCurrentIndex(job.scale)
        self.scale.currentIndexChanged.connect(self.change_scale)
        self.search=edit('店名、商品、编码')
        self.search.setText(job.query)
        self.search.textChanged.connect(lambda *_:self.filter_wait.start())
        self.only=QCheckBox('只看待改')
        self.only.toggled.connect(self.change_filter)
        self.issue=choice(['全部问题'])
        self.issue.currentIndexChanged.connect(self.change_issue)
        self.issue.hide()
        self.focus_filter=choice(['全部影响','只看预计增购','只看未达下限','只看资料待核','步长或准入限制','保障增加','保障减少','仅有库存依据','精算已完成','库存待核','仅历史参考','基本售价待核','采购价待核'])
        self.focus_filter.currentIndexChanged.connect(self.change_filter)
        self.metric_filter=choice(['数值筛选','增购金额','月销','库存位置'])
        self.metric_filter.currentIndexChanged.connect(self.change_filter)
        self.low_cut=edit('≥ 最小值',76)
        self.high_cut=edit('≤ 最大值',76)
        for c in (self.low_cut,self.high_cut):
            c.setMaximumWidth(98)
            c.textChanged.connect(lambda *_:self.filter_wait.start())
        self.reset_view=button('重置筛选',self.reset_filter)
        self.actions=menu_button('更多操作',[
            ('撤销筛选内勾选行',self.undo_checked),('撤销本行',self.undo_current),('撤销所有待改',self.undo_all),
            ('移出筛选内勾选范围',self.remove),('查看范围外草稿',self.show_outside),
            ('重新核对原策略',self.bind),('导出待修正记录',self.export_errors),
            ('仅精算勾选待改行',lambda:self.calculate_trial(True))])
        self.range_actions=tuple(self.actions.menu().actions()[2:5])
        self.batch_dialog=None
        self.check_results=button('勾选全部筛选结果',self.select_all)
        self.cancel_marks=button('清空勾选',self.uncheck)
        self.body.addLayout(row(self.scale,self.search,self.only,self.issue,self.focus_filter,
                                self.metric_filter,self.low_cut,self.high_cut,self.reset_view,
                                self.check_results,self.cancel_marks,self.actions))
        self.lo=edit('下限，空白保留')
        self.hi=edit('上限，空白保留')
        self.execution=choice(['新增兼容，修改保留','箱规兼容','严格上限'])
        self.execution.setVisible(not job.source and job.kind in (ADD,TEMP,ADJUST))
        self.execution.activated.connect(self.change_execution)
        self.apply=button('批量设量',self.uniform)
        self.numbers=QWidget()
        self.paste=button('粘贴数量',lambda:self.table.paste())
        self.lower=button('清除下限',lambda:self.uniform('minimum'))
        self.upper=button('清除上限',lambda:self.uniform('maximum'))
        self.undo_btn=button('撤销勾选',self.undo_checked)
        self.single_undo=button('撤销本行修改',lambda:self.undo(list(self.j.active)))
        self.lo_title=label('拟定下限')
        self.hi_title=label('拟定上限')
        self.lo.textEdited.connect(self.number_edited)
        self.hi.textEdited.connect(self.number_edited)
        self.numbers.setLayout(row(self.lo_title,self.lo,self.hi_title,self.hi,self.execution,self.apply,self.lower,self.upper,self.paste,self.undo_btn,self.single_undo))
        self.body.addWidget(self.numbers)
        self.fix_field=choice(list(PATCH_FIELDS))
        self.fix_field.setCurrentText('操作')
        self.fix_value=edit('选择同类异常后填修正值')
        self.fix_btn=button('修正勾选行',self.repair)
        self.fix_bar=QWidget()
        if job.source:
            self.fix_bar.setLayout(row(self.fix_field,self.fix_value,self.fix_btn,
                button('定位原策略',self.bind),button('导出问题',self.export_errors)))
            self.body.addWidget(self.fix_bar)
        self.guide=Brief()
        self.body.addWidget(self.guide)
        self.fin=Brief()
        self.fin.setObjectName('strategyImpact')
        self.delta=Brief()
        self.delta.setObjectName('strategyDelta')
        self.impact_state()
        self.delta.setStyleSheet('color:#184d68;background:#edf4f9;padding:4px 8px;')
        self.body.addWidget(self.fin)
        self.body.addWidget(self.delta)
        self.table=Table(self)
        self.table.rows.sort_value=self.sort_value
        self.table.setObjectName('configurationRows')
        self.table.rows.checkedChanged.connect(self.checked)
        self.matrix=Table(self)
        self.matrix.doubleClicked.connect(self.drilldown)
        self.stack=QStackedWidget()
        self.stack.addWidget(self.table)
        self.stack.addWidget(self.matrix)
        self.body.addWidget(self.stack,1)
        self.pages=PageBar(self.stack,'  ·  排序和批量设置按全部筛选结果，复制限本页')
        self.pages.navigated.connect(self.autosave.changed)
        self.body.addWidget(self.pages)
        self.note=Brief()
        self.body.addWidget(self.note)
        self.save=button('核对并保存全部',lambda:self.confirm(False),True)
        self.save_marked=button('仅核对并保存勾选',lambda:self.confirm(True))
        self.quit_btn=button('返回管理',self.back)
        self.recalc=button('重新核对',self.recheck)
        self.bind_btn=button('核对原记录',self.bind)
        self.discard_btn=button('放弃草稿',self.discard)
        foot=row(self.quit_btn,self.discard_btn)
        foot.addWidget(self.auto_note,1)
        for control in (self.retry_auto,self.bind_btn,self.recalc,self.save_marked,self.save):
            foot.addWidget(control)
        self.body.addLayout(foot)
        self.who.textChanged.connect(self.operator)
        self.restore_view()
        self.update_range()
        self.invalidate(persist=not job.disk)
        if job.disk and self.delay.isActive():
            self.delay.stop()
            QTimer.singleShot(0,self,lambda: self.refresh() if not self.delay.isActive() else None)
        QApplication.instance().aboutToQuit.connect(self.quitting)
        fit_dialog(self,1470,863)


    def show_group(self,kind):
        if self._view:self.view.setCurrentIndex(0)
        self.issue.setCurrentIndex(max(0,self.issue.findData(kind)) if kind else 0)

    def change_intent(self,intent):
        if intent not in ADD_MODES:return
        self.j.set_intent(intent)
        if self.intent.itemText(0)==RESELECT:
            with QSignalBlocker(self.intent):self.intent.removeItem(0)
        self.last=self.reference=None
        self.invalidate()
        self.render(restore=True)

    def show_intent(self,report=None):
        if self.j.kind!=ADD:return
        hint={UPSERT:'无记录则新增。有一条长期策略时更新原记录，留空的数量沿用原值。多条须核对。',
              CREATE_ONLY:'已有记录的店品全部跳过，包括停用及到期记录。',
              EDIT_ONLY:'只更新匹配到的原策略，没有记录的店品跳过。多条须核对。',
              LAYER:'另建常规策略，期间不得与原常规重叠。短期叠加请改用「临时调整」并指定起止日。'
              }.get(self.j.intent,'请明确选择办理方式，原草稿尚未生效。')
        self.dates.setItemText(0,'立即长期' if self.j.intent in (CREATE_ONLY,LAYER) else '新增长期，更新沿用')
        counts=(report or {}).get('operation_counts')
        if counts:
            hint='  ·  '.join(f'{k} {counts[k]:,}' for k in ('新增','更新','叠加','无变化','跳过','待核') if counts.get(k))+'    '+hint
        self.intent_note.update_text(hint)

    def date_visibility(self):
        v=self.dates.currentIndex()
        self.start.setVisible(v in (1,2))
        self.end.setVisible(v in (1,3))
        self.start.setPlaceholderText('生效 '+self.j.day)
        self.end.setPlaceholderText('截止 含当天')

    def impact_state(self,mode='waiting'):
        colors={'waiting':('#184d68','#edf4f9'),'partial':('#774012','#fff1d9'),
                'failed':('#8f271f','#fff0ef'),'ready':('#07594e','#e3f3ee')}
        if mode!=getattr(self,'impact_mode',None):
            self.impact_mode=mode
            fore,back=colors[mode]
            self.fin.setStyleSheet(f'color:{fore};background:{back};padding:5px 8px;font-weight:600;')

    def change_dates(self,index):
        self.j.period=index
        self.j.rev+=1
        self.date_visibility()
        self.start.setText((self.start.text() or self.j.day) if index in (1,2) else '')
        self.end.setText('长期' if index==2 else ('' if self.end.text()=='长期' else self.end.text()) if index in (1,3) else '')
        if index==3 and self.j.kind==ADD:
            self.start.setText(self.j.day)
        self.invalidate()

    def operator(self,x):
        self.j.operator=x.strip()
        self.owner.host._strategy_operator=self.j.operator
        self.owner.operator=self.j.operator
        self.autosave.changed()
        self.buttons()

    def common(self,k,t):
        setattr(self.j,k,t.strip())
        self.j.rev+=1
        self.invalidate()

    def problem(self,msg):
        self.note.update_text(str(msg))
        self.note.setToolTip(str(msg))
        return False

    def catalog_change(self,catalog):
        if not self.closed and self.catalog is not catalog:
            self.catalog=catalog
            self.previous={}
            self.last=self.reference=self.review=None
            self.update_range()
            self.invalidate(persist=False)

    def choose_stores(self):
        p=StorePicker(self,self.owner.stores,preselected=self.j.stores,
                      plans=Repository(self.owner.repo.path).list(),configured=self.owner.configured_stores)
        if p.exec():
            self.choose_scope(tuple(p.result_values),self.j.skus,self.j.specs)

    def choose_products(self):
        single=len(self.j.stores)==1 and self.j.kind in (ADD,TEMP,ADJUST)
        current=amounts=None
        if single:
            store=self.j.stores[0]
            current={k:active_range(r,self.j.day)[0] for (s,k),r in self.owner.ledger.items() if s==store}
            amounts={self.j.row(n)['sku']:str(self.j.edits[n]['minimum']) for n in self.j.active
                     if self.j.edits.get(n,{}).get('minimum') is not None}
        p=Picker(self,self.owner.host,preselected=self.j.skus,allow_empty=True,current=current,quantities=amounts,
                 actual_prices=True,choice_specs=self.j.specs)
        if p.exec():
            changes={}
            if single:
                for k,raw in p.result_values.items():
                    if raw and raw!=amounts.get(k):
                        try:
                            changes[k]=verify_fields(self.j,raw,'')
                        except ValueError as exc:
                            return self.problem(k+' · '+str(exc))
            self.choose_scope(self.j.stores,tuple(p.result_values),p.result_specs,changes)

    def inventory(self):
        h=self.owner.host
        return h.results if not h.input_dirty and h.job_day==self.j.day else {}

    def choose_scope(self,stores,skus,specs=None,amounts=None):
        if self.j.source:
            return
        self.pending_amounts=amounts or {}
        current=capture_editor(self,self.j,stores) if specs else {}
        catalog=self.catalog
        repo=self.owner.repo
        job=self.j.snapshot()
        self.resolving=True
        self.store_btn.setEnabled(False)
        self.product_btn.setEnabled(False)
        self.invalidate()
        self.problem('正在核对已选门店、商品和原策略…')
        self.new_specs=specs or {}
        def prepare(cancel):
            if specs:
                current.collect(cancel)
            scope,previous,_=read_scope(repo,stores,skus,specs or {},catalog,current,job.day,cancel)
            return scope,previous
        self.resolver.submit(prepare)

    def scope_details(self):
        d=QDialog(self)
        d.setWindowTitle('本次未进入配置的店品 · 重新选品后重新核对')
        v=QVBoxLayout(d)
        rows=self.j.scope_reasons
        summary=Counter(reason for s,k,reason in rows)
        t=Table(d)
        title=label('   '.join(f'{r} {n:,}' for r,n in summary.items()))
        title.setWordWrap(True)
        v.addWidget(title)
        t.show_rows(('门店编码','商品编码','排除或待核原因'),tuple(range(len(rows))),lambda i:rows[i],None)
        v.addWidget(t)
        v.addWidget(PageBar(t))
        v.addWidget(button('返回',d.accept))
        fit_dialog(d,865,515)
        d.exec()

    def on_scope(self,result,error):
        if self.closed:
            return
        self.resolving=False
        self.store_btn.setEnabled(True)
        self.product_btn.setEnabled(True)
        if error:
            self.invalidate()
            self.problem(error)
            return
        self.j.specs=self.new_specs
        self.j.resize(*result)
        if self.pending_amounts:
            self.j.edit({n:self.pending_amounts[k] for n in self.j.active if (k:=self.j.row(n)['sku']) in self.pending_amounts},'选品时设量')
            self.pending_amounts={}
        self.marked.intersection_update(self.j.active)
        self.reset_range()

    def sort_value(self,key,c):
        if self.j.scale==3:
            if c==1:
                return self.index[key][0 if self.drill and self.drill[0] else 1]
            if c in (5,6):
                return self.j.row(key).get(SIDES[c-5],'未改')
            if c==19:
                return self.index[key][0]
            if c in (9,10,11,12,20,21):
                current=self.review or self.last
                info=current['details'].get(self.index[key][:2],{}) if current else {}
                return info.get({9:'position',10:'transit',11:'gap',12:'cost',20:'month',21:'available'}[c])
        return self.values(key)[c]

    def values(self,key):
        ids=self.members[key]
        j=self.j
        s,k,_=self.index[ids[0]]
        mode=j.scale
        names=title(self.owner.stores,s),product(self.catalog,k)
        name=('全部统一',names[1],names[0],names[0]+' / '+names[1])[mode]
        fields=[set() for _ in range(6)]
        quick=j.kind==TEMP and not j.source
        ops=(self.review or self.validated or {}).get('operations',{})
        for n in ids:
            r=j.edits.get(n,{}) if quick else j.row(n)
            base=j.basis.get(self.index[n][:2],())
            b=j.original(n) if base and not quick else None
            old=(b.get('minimum'),b.get('maximum')) if b else active_range(base,j.day) if base else (None,None)
            action=ops.get(n)
            if self.mixed and action=='已跳过':
                action=(self.review or self.validated).get('explanations',{}).get(n,action)
            if j.kind==ADD and action is None:
                try:action=j.target(n)[1]
                except ValueError:action='待核'
            for f,v in zip(fields,(*old,r.get('minimum','未改'),r.get('maximum','未改'),
                                   self.issues.get(n,action or ('待改' if j.dirty(n) else '—')),action or r.get('operation',j.kind))):
                if len(f)<2:
                    f.add(v)
            if all(len(f)==2 for f in fields):
                break
        a,b,x,y,status,op=(common(f,'清除' if i in (2,3) else '未设置') for i,f in enumerate(fields))
        row=j.row(ids[0])
        identity=k if mode==1 or len(ids)==1 else '多款'
        if self.drill and mode==3:
            name=names[1-self.drill[0]]
            identity=s if self.drill[0] else k
        view=self.review or self.last
        info=view['details'].get((s,k),{}) if view and len(ids)==1 else {}
        new=range_text(*info['new']) if info else '—'
        one=len(ids)==1
        return (name,identity,len(ids),a,b,x,y,status,new,
                *(info.get(t) for t in ('position','transit','gap','cost')),
                describe(j.original(ids[0])) if one else '切到逐组合查看',row.get('reason',j.reason) if one else j.reason,
                row.get('start',j.start) if one else j.start,row.get('end',j.end) if one else j.end,
                op,ids[0] if one else '—',s if one or mode==2 else '多店',info.get('month'),info.get('available'),
                *(info.get(t) for t in ('step','old_cover','cover','cover_delta','cover_value','risk','missed','source')),
                info['proposed']-info['original'] if 'proposed' in info else None)

    def changes(self):
        if getattr(self,'pending_revision',None)!=self.j.rev:
            self.pending_keys=self.j.pending()
            self.pending_revision=self.j.rev
        return self.pending_keys

    def checked(self):
        # Preserve unrelated and temporarily hidden checks, including mixed grouped rows.
        for k in self.ticked-self.old_ticks:
            self.marked.update(self.members[k])
        for k in self.old_ticks-self.ticked:
            self.marked.difference_update(self.members[k])
        self.old_ticks=set(self.ticked)
        self.selection()
        self.buttons()
        self.autosave.changed()

    def visible_marks(self):
        return self.marked.intersection(self.filtered)

    def targets(self):
        return self.visible_marks() if self.marked else self.filtered

    def selection(self):
        if not hasattr(self,'filtered'):
            return
        j=self.j
        grid=not self._view
        active=self.visible_marks() if grid else set()
        count=len(active) if self.marked else len(self.filtered)
        scope='筛选内勾选' if self.marked else '全部筛选结果'
        self.apply.setText(f'设置{scope} {count:,} 组')
        self.upper.setText(f'清除上限 · {count:,} 组')
        self.lower.setText(f'清除下限 · {count:,} 组')
        writable=grid and not self.resolving
        self.numbers.setEnabled(bool(count) and writable)
        self.undo_btn.setEnabled(bool(active))
        if j.source:
            self.fix_btn.setEnabled(bool(active) and writable)
        total=len(j.active)
        if self.simple:
            n=next(iter(j.active))
            s,k,_=self.index[n]
            base=j.original(n)
            text=title(self.owner.stores,s)+' / '+product(self.catalog,k)+'  ·  '+k+'  ·  '+describe(base)
            if base:
                text+='  ·  原因 '+str(base.get('reason') or '—')
        else:
            text=f'全局 {len(j.stores):,} 店 / {len(j.skus):,} 款 · 配置 {total:,} 组'
            if j.specs:
                text+=' · 候选 '+format(total+j.excluded+j.unresolved,',')+' 组'
            if self.drill:
                text+=f' · 局部 {len(self.local_seed):,} 组'
            text+=f' · 筛选内 {len(self.filtered) if grid else len(self.matrix.rows.identities):,} {"组" if grid else "行"} · 勾选 {len(self.marked):,}'
            if grid and self.marked-active:
                text+=f'（隐藏 {len(self.marked-active):,}）'
            if j.unresolved or j.excluded:
                text+=f' · 资料待核 {j.unresolved:,} · 排除 {j.excluded:,}'
        self.range_detail.setVisible(bool(j.scope_reasons))
        self.scope_note.update_text(text)
        if self._view in (1,2):
            hint='双击'+('门店' if self._view==1 else '商品')+'直接调整，点击金额列可按投入排序。筛选只影响显示，金额按全局方案汇总。'
        elif self._view==3:
            hint='双击浅绿色拟定数量可直接修改。联动影响、多个原策略及复杂操作只读。未知金额不计为 0。'
        elif j.source:
            hint='保留原表行和原件。只修正筛选内勾选行，保存时核对整张表。'
        elif j.kind in (STOP,RESUME):
            hint='只办理已定位的原策略。需要缩小提交范围可选择仅保存勾选。'
        elif self.simple and j.kind!=CLEAR:
            hint='输入直接更新草稿。留空沿用原值，上限 0 表示停止新增补货。'
        elif j.kind==CLEAR:
            hint=f'点击清除一侧限制，仅作用于{scope} {count:,} 组。上限 0 与清除上限含义不同。'
        elif self.drill:
            hint='点击增购金额或月销列排序。双击绿色列可改量，撤销局部勾选回到本次进入时的值。'
        elif j.kind==TEMP:
            hint='临时调整保留长期值，截止日含当天。下限取大，上限取小。'
        else:
            hint='双击浅绿色列可设量或粘贴。批量只对'+scope+'生效，未填的一侧保持不变。'
        if grid and self.marked and not count:
            hint='勾选都在筛选范围外。请勾选当前行或清空勾选后再操作。'
        self.guide.update_text(self.filter_error or hint)
        if grid and not self.simple and (self.lo.text() or self.hi.text()) and j.kind!=CLEAR:
            self.batch_hint()
        self.delta_note()

    def uncheck(self):
        self.marked.clear()
        self.remember()
        self.render(restore=True)
        self.buttons()
        self.autosave.changed()

    def select_all(self):
        self.marked.update(self.filtered)
        self.remember()
        self.render(restore=True)
        self.buttons()
        self.autosave.changed()

    def sync_single(self):
        if not self.simple:
            if self.single_id is not None:
                self.lo.clear()
                self.hi.clear()
                self.single_id=None
            return
        n=next(iter(self.j.active))
        self.single_id=n
        row=self.j.row(n)
        original=self.j.original(n) or {}
        for side,control in zip(SIDES,(self.lo,self.hi)):
            value=row.get(side,original.get(side))
            text='清除' if side in row and value is None else '' if value is None else str(value)
            if control.text()!=text:
                control.setText(text)

    def change_execution(self,*_):
        if self.simple and self.single_id in self.j.active:
            self.j.edit({self.single_id:{'upper_mode':self.execution.currentText() if self.execution.currentIndex() else None}})
            self.after_quantity()

    def number_edited(self,*_):
        if not self.simple:
            self.hint_wait.start()
            return
        n=self.single_id
        if n is None or n not in self.j.active:
            return
        patch=dict(self.j.edits.get(n,{}))
        for side,control in zip(SIDES,(self.lo,self.hi)):
            if control is not self.sender():
                continue
            raw=control.text().strip()
            if not raw:
                patch.pop(side,None)
            else:
                # Keep even unfinished input in the business draft. The common validator blocks saving it.
                patch[side]=None if raw=='清除' else raw
        self.j.edits.pop(n,None)
        if patch:
            self.j.edit({n:patch})
        else:
            self.j.rev+=1
        self.after_quantity()

    def batch_hint(self):
        if self.closed or self.simple or self._view:
            return
        fields={k:x.text().strip() for k,x in zip(SIDES,(self.lo,self.hi)) if x.text().strip()}
        if not fields:
            self.guide.update_text('批量设置覆盖当前筛选的所有页，有勾选时仅改筛选内勾选项。双击浅绿色单元格可直接修改。')
            return
        ids=self.targets()
        self.guide.update_text(self.batch_description(ids,fields))

    def batch_description(self,ids,fields):
        values=set()
        changed=0
        for n in ids:
            prev=self.j.edits.get(n,{})
            if self.j.kind in (ADJUST,CLEAR):
                prev={**(self.j.original(n) or {}),**prev}
            values.add(tuple(str(prev.get(k,'未改')) for k in fields))
            if any(k in prev and str(prev[k])!=str(v) for k,v in fields.items()):
                changed+=1
        names='、'.join('下限' if k=='minimum' else '上限' for k in fields)
        target='筛选内勾选' if self.marked else '全部筛选结果'
        return (f'{target} {len(ids):,} 组 · 设置{names} · 覆盖已有设置 {changed:,} 组 · '+
                ('含差异化设置，未填字段保持不变' if len(values)>1 else '未填字段保持不变'))

    def patch(self,edits):
        return self.apply_cells((self.members[key],col-5,raw) for key,col,raw in edits)

    def apply_cells(self,cells):
        if self.busy or self.resolving:
            return self.problem('范围或提交仍在核对，请稍后修改。')
        updates={}
        try:
            for ids,side,raw in cells:
                change=verify_fields(self.j,raw if side==0 else '',raw if side==1 else '')
                for n in ids:
                    updates.setdefault(n,{}).update(change)
            if len(updates)>1:
                fields='、'.join(t for k,t in zip(SIDES,('下限','上限')) if any(k in ch for ch in updates.values()))
                overwritten=sum(any(k in self.j.edits.get(n,{}) and self.j.edits[n][k]!=v for k,v in ch.items())
                                for n,ch in updates.items())
                desc=(f'本次将修改当前单元格涉及的 {len(updates):,} 组{fields}，覆盖 {overwritten:,} 组已有草稿。'
                      '\n粘贴按排序可跨页，分组编辑作用于筛选内整组对象。仅修改草稿，继续吗？')
                # Do not start a superseded whole-store simulation while Qt is
                # in the nested event loop for scope authorization.
                restart=self.review is None and bool(self.changes())
                self.delay.stop()
                self.worker.stop()
                rev=self.j.rev
                if self.batch_dialog is None:
                    box=self.batch_dialog=QMessageBox(self)
                    box.setWindowTitle('核对批量范围')
                    box.setIcon(QMessageBox.Icon.Question)
                    box.setStandardButtons(QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No)
                    box.setDefaultButton(QMessageBox.StandardButton.No)
                self.batch_dialog.setText(desc)
                if self.batch_dialog.exec()!=QMessageBox.StandardButton.Yes:
                    if restart:
                        self.delay.start()
                    return False
                if rev!=self.j.rev or not updates.keys()<=self.j.active:
                    self.invalidate(persist=False)
                    return self.problem('批量范围已变化，请重新核对后再修改。')
            self.j.edit(updates,'编辑或粘贴数量')
        except ValueError as exc:
            return self.problem(exc)
        self.after_quantity()
        self.sync_single()
        return True

    def after_quantity(self):
        self.invalidate()
        for m in (self.table.rows,self.matrix.rows):
            m.cache.clear()
            if m.rowCount():
                m.dataChanged.emit(m.index(0,0),m.index(m.rowCount()-1,m.columnCount()-1))

    def uniform(self,side=None):
        try:
            updates=verify_fields(self.j,self.lo.text(),self.hi.text()) if not side else {
                side:'清除' if self.j.source else None}
            if self.filter_wait.isActive():
                self.change_filter()
                return self.problem('筛选范围刚刚更新，请确认行数后再设置。')
            ids=self.targets()
            if not ids or self._view or self.resolving or self.busy:
                return self.problem('请先选定本次可修改的范围。')
            if side and len(ids)>1:
                if QMessageBox.question(self,'核对清除范围',self.batch_description(ids,updates)+'。确定清除这一侧？')!=QMessageBox.StandardButton.Yes:
                    return
            if not side and self.execution.isVisible() and self.execution.currentIndex():
                updates['upper_mode']=self.execution.currentText()
            self.j.edit(dict.fromkeys(ids,updates),'批量设量')
        except ValueError as exc:
            return self.problem(exc)
        self.after_quantity()
        if not self.simple:
            self.lo.clear()
            self.hi.clear()
        self.sync_single()
        self.selection()


    def repair(self):
        ids=self.visible_marks()
        if not ids:
            return self.problem('先勾选要修正的原表行。')
        if not any(ids<=lines for lines in self.issue_sets.values()) and self.issue_sets:
            return self.problem('请先按一种待修正原因筛选，再勾选同类问题。')
        field=PATCH_FIELDS[self.fix_field.currentText()]
        value=self.fix_value.text().strip()
        if field in ('id','revision'):
            return self.problem('编号和版本从「定位原策略」重新核对，不能手填覆盖版本。')
        patch={field:value}
        if field=='operation' and value=='新增':
            if any(self.j.row(n).get('id') for n in ids):
                return self.problem('已有原策略编号的行不能直接改成新增。请回原记录核对。')
            patch.update(revision=None)
        if not value or (field=='operation' and value not in ('新增','修改','启用','停用')):
            return self.problem('请填有效修正值。操作支持新增、修改、启用、停用。')
        self.j.edit(dict.fromkeys(ids,patch),'原位修正')
        self.marked.difference_update(ids)
        self.reset_range()

    def undo(self,ids):
        if not ids:
            return self.problem('请先勾选待撤销的行。')
        if self.drill:
            try:
                self.j.undo_local(ids,self.local_seed)
            except ValueError as exc:
                return self.problem(exc)
        else:
            self.j.undo(ids)
        self.marked.difference_update(ids)
        self.after_quantity()
        self.change_filter()

    def undo_checked(self):
        self.undo(self.visible_marks())

    def undo_current(self):
        key=self.table.current()
        if self.j.scale!=3 or key is None:
            return self.problem('切到逐组合后，在需要撤销的那一行操作。')
        self.undo([key])

    def undo_all(self):
        if QMessageBox.question(self,'撤销待改量','撤销当前作业所有待改量和表内修正？正式策略不变。')==QMessageBox.StandardButton.Yes:
            self.j.undo(list(self.j.rows))
            self.marked.clear()
            self.reset_range()

    def remove(self):
        if self.j.source:
            return self.problem('Excel 作业需整表核对。重复行请修正或回原表整理。')
        ids=self.visible_marks()
        if not ids:
            return self.problem('请先勾选要移出的行。')
        self.j.active.difference_update(ids)
        self.j.renumber()
        self.j.rev+=1
        self.marked.difference_update(ids)
        self.reset_range()

    def show_outside(self):
        outside=sorted(self.j.rows.keys()-self.j.active)
        if not outside:
            return self.problem('无移出的行。筛选外的行请点重置筛选查看。')
        d=QDialog(self)
        d.setWindowTitle('移出的组合 · 勾选后才重新纳入')
        v=QVBoxLayout(d)
        t=Table(d)
        marked=set()
        t.show_rows(('门店','商品','新下限','新上限'),outside,
            lambda n:(*self.index[n][:2],*(self.j.row(n).get(k,'未改') for k in SIDES)),marked)
        v.addWidget(t)
        v.addWidget(PageBar(t,'  ·  可跨页勾选'))
        count=label('已勾选 0 / '+f'{len(outside):,} 组')
        def update_count():
            count.setText(f'已勾选 {len(marked):,} / {len(outside):,} 组')
        def select_all():
            marked.update(outside)
            t.rows.cache.clear()
            t.viewport().update()
            update_count()
        t.rows.checkedChanged.connect(update_count)
        v.addLayout(row(button('勾选全部移出项',select_all),count,None,
                        button('返回',d.reject),button('重新纳入勾选组合',d.accept,True)))
        fit_dialog(d,830,470)
        if d.exec() and marked:
            if self.j.specs and any(pair_of(self.j.row(n)) not in self.j.routes
                    and self.j.row(n)['sku'] in self.j.specs for n in marked):
                return self.problem('原供货条件不再匹配，请重新选品核对范围。')
            self.j.active.update(marked)
            self.j.renumber()
            self.j.rev+=1
            self.reset_range()


    def bind(self):
        n=self.table.current()
        if self.j.scale!=3 or n is None or n not in self.allowed:
            return self.problem('请在逐组合中点击需要重新核对的记录。')
        raw=self.j.row(n)
        s,k=pair_of(raw)
        entries=self.owner.repo.list([s],sku=k)
        choices=[p for p in entries if not raw.get('id') or p['id']==raw['id']]
        if not choices and self.j.kind not in (ADD,TEMP):
            return self.problem('该店品没有匹配的原记录。请核对门店和商品编码。')
        old=self.j.original(n)
        tip='草稿依据  '+describe(old)+'\n拟修改  '+str({k:v for k,v in self.j.edits.get(n,{}).items() if k in SIDES})
        if self.j.kind==ADD and self.j.intent in (UPSERT,EDIT_ONLY) and raw.get('id') and not entries:
            return self.problem('原记录已失效，请核对后重新选择。')
        if self.j.kind==ADD and self.j.intent in (UPSERT,EDIT_ONLY) and entries:
            choices=[p for p in entries if p['enabled'] and (not p['end'] or p['end']>=self.j.day)]
            if not choices:return self.problem('原策略已停用或到期。请先在全部策略记录中明确处理。')
        elif self.j.kind in (ADD,TEMP):
            if QMessageBox.question(self,'重新核对重叠范围',tip+'\n当前正式规则\n'+
                    '\n'.join(map(describe,entries))+'\n按当前规则重新核对新增？')==QMessageBox.StandardButton.Yes:
                self.j.basis[s,k]=entries
                self.j.rev+=1
                self.invalidate()
            return
        names=[describe(p)+'  '+p['id'] for p in choices]
        value,ok=QInputDialog.getItem(self,'核对原策略及版本',tip+'\n选择最新正式记录为本次依据',names,0,False)
        if ok:
            self.j.rebind(n,entries,choices[names.index(value)])
            self.reset_range()

    def export_errors(self):
        if self.review and self.review.get('proposal',{}).get('notices'):
            self.owner.perform(lambda:self.owner.export('errors',self.review['proposal']['notices']))
        else:
            self.problem('当前没有已核对的问题清单。')

    def invalidate(self,*,persist=True):
        self.clear_trial()
        self.coverage_note.update_text('库存保障按售价 · 采购影响按采购价')
        self.worker.stop()
        self.impact_state()
        self.delay.stop()
        if self.review and self.review['key']!=(self.j.uid,self.j.rev):
            self.reference=self.review
        self.review=None
        self.issues={}
        self.issue_sets={}
        self.table.rows.cache.clear()
        self.matrix.rows.cache.clear()
        if persist:
            self.autosave.changed()
        if self.changes():
            self.fin.update_text('正在更新 · '+('下方测算为上轮参考，不能提交' if self.last else '核对库存、价格与策略依据'))
            if not self.resolving:
                self.delay.start()
        else:
            self.last=self.reference=None
            self.fin.update_text('设置数量后自动测算。未知库存、在途和采购成本不计为 0。')
            if self._view:
                self.matrix.show_rows(('尚无待改',),[],lambda k:())
        self.delta_note()
        self.buttons()

    def recheck(self):
        if self.busy or self.resolving:
            return
        self.j.day=today()
        self.day_notice.setText('核对日 '+self.j.day)
        self.previous={}
        self.invalidate()
        self.delay.stop()
        self.refresh()

    def buttons(self):
        j=self.j
        keys=self.changes()
        report=self.review or self.validated
        self.show_intent(report)
        eligible=keys & self.marked
        outside=len(j.pending(outside=True)) if len(j.rows)!=len(j.active) else 0
        hidden=len(keys-set(self.filtered)) if not self._view and len(self.filtered)<len(j.active) else 0
        reason=''
        count=len(keys)
        picked=len(eligible)
        if report and not report['issues']:
            # The worker already counted distinct changed pairs. Do not rebuild
            # the 90k-row map on every tab change, operator keystroke or scroll.
            count=report['summary']['changed']
            if eligible:
                if report.get('view_only'):
                    picked=len({self.index[n][:2] for n in eligible & report['modified']})
                else:
                    picked=len({pair_of(c['values']) for c in report['proposal']['changes'] if c['line'] in eligible})
        if self.resolving:
            reason='正在读取配置范围'
        elif j.day!=today():
            reason='原作业日期已变化，点重新核对采用今天'
        elif not j.active:
            reason='选择门店和商品，或从「更多操作」重新纳入范围外草稿'
        elif not keys:
            reason='请编辑数量或要调整的字段'
        elif j.kind==ADD and j.intent not in ADD_MODES:
            reason='请选择办理方式'
        elif (j.kind==TEMP or j.kind==ADD and j.intent in (LAYER,CREATE_ONLY)) and not j.reason:
            reason='请填写经营原因'
        elif self.dates.currentIndex()==1 and (not j.start or not j.end):
            reason='请明确填写起止日期'
        elif self.dates.currentIndex()==2 and not j.start or self.dates.currentIndex()==3 and not j.end:
            reason='请补齐所选生效方式的日期'
        elif not report:
            reason='正在核对待改内容'
        elif not j.operator:
            reason='请在右上填写本次经办人'
        if self.mixed:
            from strategy_adjustment_ui import buttons
            self.measure.setEnabled(bool(report and keys) and not (self.busy or self.trial_active or self.resolving))
            return buttons(self,report,keys,eligible,reason,hidden,outside)
        if report and report['issues']:
            blocked=f"待修正 {len(report['issues']):,} 行 · "+next(iter(report['issues'].values()))
        elif not count:
            blocked='当前范围全部跳过或无变化，无需保存' if j.kind==ADD else '与已有策略一致，无需生成版本'
        else:
            blocked=''
        self.measure.setEnabled(bool(report and keys) and not (self.busy or self.trial_active or self.resolving))
        self.save.setEnabled(not self.busy and not reason and not blocked)
        self.save_marked.setEnabled(not self.busy and not reason and not j.source and bool(picked)
                                    and not (report and set(report['issues'])&eligible))
        self.save.setText(f'核对并保存全部 {count:,} 组' if not self.simple else '核对并保存')
        self.save_marked.setText(f'仅核对并保存勾选 {picked:,} 组')
        self.save_marked.setVisible(not j.source and bool(self.marked) and not self.simple)
        status=f'全局待核对 {len(keys):,} 行'
        if report and not report['issues']:
            status+=f' · 实际变更 {count:,} 组'
        if hidden:
            status+=f' · 含隐藏待改 {hidden:,} 行'
        if self.marked:
            status+=f' · 勾选待改 {len(eligible):,} 行'
        if outside:
            status+=f' · 范围外保留 {outside:,} 行'
        if j.kind==ADD:
            self.bind_btn.setVisible(self._view==0 and bool(self.issue_sets) and not self.drill)
        self.problem(status+'    |    '+(reason or blocked or '未确认前不影响正式策略'))

    def build_args(self,j,keys):
        h=self.owner.host
        sources=capture_editor(self,j,{self.index[n][0] for n in keys})
        return (j,keys,self.owner.repo,self.owner.stores,self.catalog,sources,sources,
                h.profile,stamp(h,self.catalog,j.day),self.previous)

    def refresh(self):
        if self.closed or self.resolving or self.busy:
            return
        keys=tuple(sorted(self.changes()))
        if not keys:
            return self.buttons()
        args=self.build_args(self.j.snapshot(),keys)
        self.fin.update_text('后台核对配置和库存保障，可继续编辑'+(' · 所示金额为上轮参考' if self.last else ''))
        signal=self.model_progress
        early=self.rules_available
        serial=self.worker.serial+1
        def work(cancel):
            def advance(i,total):
                if not cancel.is_set():
                    signal.emit(args[0].rev,i,total)
            from strategy_trial_summary import restore
            cached=restore(*args,cancel)
            if cached:
                return cached
            return run_review(*args,cancel,progress=advance,publish=lambda r:early.emit(serial,r))
        self.worker.submit(work)

    def show_progress(self,rev,i,total):
        if not self.closed and not self.review and self.j.rev==rev and not self.busy and not self.trial_active:
            self.fin.update_text(f'正在更新 · 核对第 {i} / {total} 家门店，可继续编辑或返回管理'+
                                 (' · 所示金额为上轮参考' if self.last else ''))

    def on_review(self,r,error):
        if self.closed:
            return
        if self.busy:
            serial=self.worker.serial
            QTimer.singleShot(120,self,lambda:self.on_review(r,error) if serial==self.worker.serial else None)
            return
        if error:
            self.impact_state('failed')
            self.fin.update_text('计算失败 · '+('仅可保存已核规则' if self.validated else '请重新核对'))
            return self.problem(error)
        if r['key']!=(self.j.uid,self.j.rev):
            return
        if r['stamp']!=stamp(self.owner.host,self.catalog,self.j.day):
            return self.invalidate(persist=False)
        if any(t.state()==t.State.EditingState for t in (self.table,self.matrix)):
            serial=self.worker.serial
            QTimer.singleShot(90,self,lambda:self.on_review(r,'') if self.worker.serial==serial else None)
            return
        self.remember()
        self.review=self.last=self.validated=r
        from strategy_sources_ui import brief
        self.coverage_note.update_text(brief(r))
        self.previous=r['cache']
        self.issues=r['issues']
        self.issue_sets=r['groups']
        key=self.issue.currentData() or self.issue_key
        with QSignalBlocker(self.issue):
            self.issue.clear()
            self.issue.addItem('全部行')
            for k,lines in self.issue_sets.items():
                self.issue.addItem(f'{k} {len(lines):,}',k)
            self.issue.setCurrentIndex(max(0,self.issue.findData(key)))
            self.issue_key=self.issue.currentData()
        a=r['summary']
        state=('部分待核，可先办其他项' if self.mixed and self.issues and len(self.issues)<len(r['keys']) else
               '配置待修正' if self.issues else '精算部分待核' if r['model_errors'] else
               '仅理论测算' if not a['increase_known'] else '部分待核' if a['waiting'] else '精算完成')
        self.impact_state('failed' if self.issues else 'ready' if state=='精算完成' else 'partial')
        if not self.trial_active:
            self.fin.update_text(state+'  |  '+summary(r))
        self.change_filter(restore=True,save=False)
        self.reconnect_trial()

    def freeze_marked(self,snapshot,keys):
        if self.subset_trial and self.subset_trial['keys']==keys:
            return dict(self.subset_trial)
        args=self.build_args(snapshot,keys)
        def work(progress,cancel):
            return run_review(*args,cancel)
        return run(self,work,(),'核对勾选范围 · 只引用同一范围的测算')

    def commit_frozen(self,snapshot,frozen,inventory,loaded,profile,progress,cancel):
        verify_stock(frozen,inventory,self.catalog,snapshot.day,cancel)
        if frozen.get('audit'):
            from strategy_measure import verify_model
            verify_model(snapshot,frozen,inventory,loaded,profile,cancel)
        if snapshot.specs:
            probe=dict(requests=frozen['proposal']['requests'],notices=[])
            check_scope(snapshot,probe,inventory,self.catalog,cancel)
            if probe['notices']:
                raise ValueError(probe['notices'][0]['reason'])
        return commit(snapshot,frozen,self.owner.repo,self.owner.manager.cache,self.owner.stores,
                      snapshot.operator,progress,cancel)

    def confirm(self,marked=False):
        if self.busy or not (self.review or self.validated) or not (self.save_marked if marked else self.save).isEnabled():
            return
        if self.filter_wait.isActive():
            self.change_filter()
        full=self.review or self.validated
        pending=self.changes()
        scope=self.visible_marks() if self.mixed and not self._view else self.marked
        keys=tuple(sorted(pending & scope if marked else pending))
        if not keys or tuple(sorted(pending))!=full['keys'] or stamp(self.owner.host,self.catalog,self.j.day)!=full['stamp']:
            return self.invalidate()
        if not self.autosave.drain():
            return
        self.busy=True
        self.measure.setEnabled(False)
        self.save.setEnabled(False)
        self.save_marked.setEnabled(False)
        done=False
        message=''
        try:
            snapshot=self.capture()
            if self.mixed:
                from strategy_adjustment_ui import choose
                choice=choose(self,snapshot,full,keys)
                if not choice:return
                keys,frozen=choice
            else:
                frozen=self.freeze_marked(snapshot,keys) if keys!=full['keys'] or full.get('view_only') else dict(full)
            if full.get('view_only') and keys==full['keys'] and (full['roster']!=frozen['roster'] or
                    full['store_versions']!=frozen['store_versions'] or full['summary']!=frozen['summary'] or
                    full['inputs']!=frozen['inputs'] or full['complete']!=frozen['complete']):
                raise ValueError('本次重验发现策略或测算依据变化，请重新核对。')
            if ((self.review or self.validated) is not full or snapshot.rev!=self.j.rev or frozen['keys']!=keys or
                    frozen['stamp']!=stamp(self.owner.host,self.catalog,self.j.day)):
                raise ValueError('作业或输入依据已变化，请重新核对。')
            if frozen['issues'] or not frozen['proposal']['changes'] and not self.mixed:
                raise ValueError(next(iter(frozen['issues'].values()),'所选范围未发生实际变化。'))
            remain=len(pending)-len(keys)+len(snapshot.pending(outside=True))
            frozen['scope_note']=('仅保存勾选' if marked else '全部配置范围')+f' · 核对 {len(keys):,} 行 · 另保留 {remain:,} 行草稿'
            hidden=len(set(keys)-set(self.filtered)) if not self._view else None
            frozen['scope_note']+=f' · 含隐藏 {hidden:,} 行' if hidden is not None else ' · 汇总筛选不改变提交范围'
            if self.mixed:
                a=frozen['adjustment']
                a['withheld']=full['operation_counts'].get('待确认新增',0)-len(a['authorized'])
                a['issues']=len(full['issues'])
                frozen['scope_note']+=f" · 跳过 {len(a['skipped']):,} · 暂缓新增 {a['withheld']:,} · 待核 {a['issues']:,}"
            d=Confirmation(self,snapshot,frozen)
            try:
                if not d.exec():
                    return
            finally:
                d.deleteLater()
            if ((self.review or self.validated) is not full or self.j.rev!=snapshot.rev or self.j.operator!=snapshot.operator or
                stamp(self.owner.host,self.catalog,self.j.day)!=frozen['stamp']):
                raise ValueError('核对依据已变化，请重新核对。')
            h=self.owner.host
            final_sources=capture_editor(self,snapshot,frozen['pairs'])
            saved,kept=run(self,self.commit_frozen,(snapshot,frozen,final_sources,final_sources,h.profile),
                    '保存商品经营策略',cancellable=False)
            counts=Counter(p['action'] for p in saved)
            self.owner.operator=snapshot.operator
            self.owner.receipt='已保存 '+str(len(saved))+' 条 · '+'  '.join(f'{k} {v}' for k,v in counts.items())
            if self.mixed:
                self.owner.receipt+=f" · 跳过 {len(a['skipped']):,} · 暂缓新增 {a['withheld']:,} · 待核 {a['issues']:,}"
            if kept:
                self.owner.receipt+=f' · 另保留 {remain:,} 行，点「未完成作业」继续'
            self.owner.receipt+=' · 回执 '+frozen['token'][:10]+' · 已冻结作业保持原样，新作业按生效日期采用'
            self.owner.host.__dict__.pop('_product_holding_scope_cache',None)
            done=True
            self.accept()
            self.owner.host.daily_desk.schedule()
        except Exception as exc:
            message='保存未确认，请核对当前记录。'+str(exc)
            self.busy=False
            self.previous={}
            self.invalidate(persist=False)
            self.problem(message)
        finally:
            if self.busy and not done:
                self.busy=False
                self.buttons()
                if self.review is None:
                    self.invalidate(persist=False)

    def ensure_written(self):
        if self.resolving or self.busy or self.autosave.draining:
            return self.problem('正在核对，请稍后返回。')
        focus=QApplication.focusWidget()
        if focus and self.isAncestorOf(focus):
            focus.clearFocus()
        if self.filter_wait.isActive():
            self.change_filter()
        self.autosave.changed()
        return self.autosave.drain()

    def back(self):
        self.reject()

    def discard(self):
        if self.busy or self.autosave.draining:
            return
        if QMessageBox.question(self,'放弃配置作业','放弃这次作业及已存草稿？正式策略不变。')==QMessageBox.StandardButton.Yes:
            try:
                self.autosave.drain(flush=False)
                abandon(self.owner.repo,self.j)
                self.done(QDialog.DialogCode.Rejected)
            except Exception as exc:
                self.problem(str(exc))

    def reject(self):
        if self.closed:
            return
        if self.ensure_written():
            self.leaving=True
            if self.previous and self.review and self.review['inputs'] and len(self.review['details'])<=25000:
                owner=self.owner
                key=self.j.uid,self.j.disk
                owner.last_trial=(*key,self.previous)
                def expire():
                    if owner.last_trial and owner.last_trial[:2]==key:
                        owner.last_trial=None
                QTimer.singleShot(120000,owner,expire)
            self.done(QDialog.DialogCode.Rejected)
        elif self.autosave.failed:
            if QMessageBox.question(self,'自动保存未完成',self.autosave.failed+
                '\n请留在本页继续核对，或明确放弃本窗口尚未保存的修改并退出。已存草稿不删除。确定放弃未保存的修改？',
                QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)==QMessageBox.StandardButton.Yes:
                self.done(QDialog.DialogCode.Rejected)

    def quitting(self):
        for task in self.running.values():
            task.pause.set()
        if not self.closed and not self.busy:
            self.worker.stop()
            self.ensure_written()

    def done(self,result):
        self.closed=True
        self.clear_trial(detach=getattr(self,'leaving',False))
        for work in (self.delay,self.worker,self.filter_wait,self.resolver,self.hint_wait):
            work.stop()
        self.autosave.close()
        super().done(result)
