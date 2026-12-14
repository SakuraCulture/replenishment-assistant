"""One business editor, four projections, one frozen review and one authorization."""
from collections import Counter,defaultdict
from functools import partial
from datetime import date
from PySide6.QtCore import QTimer,Qt,QSignalBlocker
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QWidget,QCheckBox,QInputDialog,QMessageBox,
                               QStackedWidget,QApplication,QDialogButtonBox)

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
from strategy_job import (ADD,ADJUST,TEMP,STOP,RESUME,CLEAR,MODES,SIDES,Job,abandon,save_job,
                          pair_of,describe,commit)
from strategy_analysis import run_review,stamp
from strategy_tables import (edit,choice,Table,Confirmation,analysis_table,title,product,summary,fmt)
from ui_controls import label,button
from work_repository import today

HEADERS=('店品','商品编码','涉及组数','原下限','原上限','新下限','新上限','待核或修正','拟有效区间','库存位置',
         '有效在途','理论缺口','预计增购金额','原记录','经营原因','生效日','截止日','操作','源行','门店编码')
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


class Editor(QDialog):
    def __init__(self,owner,job):
        super().__init__(owner)
        self.owner,self.j=owner,job
        self.catalog=owner.manager.data
        self.setWindowTitle('商品经营策略 · 策略配置工作台')
        self.setObjectName('strategyConfiguration')
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        self.review=None
        self.previous={}
        self.filtered=[]
        self.members={}
        self.marked=set(job.marks)
        self.explicit=bool(job.marks) or job.only_marked
        self.pending_amounts={}
        self.issues={}
        self.issue_sets={}
        self.drill=job.drill
        self.busy=False
        self.closed=False
        self.persisted=job.rev if job.disk else -1
        self.worker=LatestRead(self)
        self.worker.ready.connect(self.on_review)
        self.delay=when(self,340,self.refresh)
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
        self.who.setText(job.operator or getattr(owner,'operator',''))
        self.j.operator=self.who.text().strip()
        self.who.setMaxLength(60)
        self.who.setMaximumWidth(185)
        self.body.addLayout(row(self.head,label('作业 '+job.uid[:8]),None,label('核对日 '+job.day),
                                label('维护人员'),self.who))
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
        self.scope_bar.addWidget(self.scope_note,1)
        self.body.addLayout(self.scope_bar)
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
        self.reset_view=button('重置筛选',self.reset_filter)
        self.actions=menu_button('更多操作',[
            ('撤销勾选行',self.undo_checked),('撤销本行',self.undo_current),('撤销所有待改',self.undo_all),
            ('移出勾选范围',self.remove),('查看范围外草稿',self.show_outside),
            ('重新核对原策略',self.bind),('导出待修正记录',self.export_errors)])
        self.check_results=button('勾选当前结果',self.select_all)
        self.cancel_marks=button('取消勾选',self.uncheck)
        self.body.addLayout(row(self.scale,self.search,self.only,self.issue,self.reset_view,
                                self.check_results,self.cancel_marks,self.actions))
        self.lo=edit('下限，空白保留')
        self.hi=edit('上限，空白保留')
        self.apply=button('批量设量',self.uniform)
        self.numbers=QWidget()
        self.paste=button('粘贴数量',lambda:self.table.paste())
        self.lower=button('清除下限',lambda:self.uniform('minimum'))
        self.upper=button('清除上限',lambda:self.uniform('maximum'))
        self.undo_btn=button('撤销勾选',self.undo_checked)
        self.numbers.setLayout(row(self.lo,self.hi,self.apply,self.lower,self.upper,self.paste,self.undo_btn))
        self.numbers.setVisible(job.kind not in (STOP,RESUME))
        for b in (self.lo,self.hi,self.apply,self.paste):
            b.setVisible(job.kind!=CLEAR)
        if job.kind in (ADD,TEMP):
            self.lower.hide()
            self.upper.hide()
        self.body.addWidget(self.numbers)
        self.fix_field=choice(list(PATCH_FIELDS))
        self.fix_field.setCurrentText('操作')
        self.fix_value=edit('选择同类异常后填修正值')
        self.fix_btn=button('修正勾选行',self.repair)
        if job.source:
            self.body.addLayout(row(self.fix_field,self.fix_value,self.fix_btn,
                button('定位原策略',self.bind),button('导出问题',self.export_errors)))
        self.guide=Brief()
        self.body.addWidget(self.guide)
        self.view=choice(['编辑策略','按门店汇总','按商品汇总','店品明细'])
        self.view.currentIndexChanged.connect(self.change_view)
        self.fin=Brief()
        impact=row(self.view)
        impact.addWidget(self.fin,1)
        self.body.addLayout(impact)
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
        self.note=Brief()
        self.body.addWidget(self.note)
        self.submit_checked=QCheckBox('本次只保存勾选行')
        self.submit_checked.setVisible(not job.source)
        self.submit_checked.setChecked(job.only_marked)
        self.submit_checked.toggled.connect(self.change_submission)
        self.save=button('核对并保存',self.confirm,True)
        self.draft_btn=button('保存草稿',self.store)
        self.body.addLayout(row(button('放弃本次作业',self.discard),self.draft_btn,button('保留草稿并返回',self.back),
                                None,self.submit_checked,button('核对原记录',self.bind),button('重新测算',self.recheck),self.save))
        self.who.textChanged.connect(self.operator)
        self.update_range()
        fit_dialog(self,1470,863)

    def date_visibility(self):
        v=self.dates.currentIndex()
        self.start.setVisible(v in (1,2))
        self.end.setVisible(v in (1,3))
        self.start.setPlaceholderText('生效 '+self.j.day)
        self.end.setPlaceholderText('截止 含当天')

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
        self.persisted=-1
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
            self.invalidate()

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
                 actual_prices=bool(self.inventory()),choice_specs=self.j.specs)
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
        current=self.inventory().copy()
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
            scope,previous,_=read_scope(repo,stores,skus,specs or {},catalog,current,job.day,cancel)
            return scope,previous
        self.resolver.submit(prepare)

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
        self.explicit=False
        self.marked.clear()
        self.reset_filter()

    def update_range(self):
        j=self.j
        self.index={}
        for n in j.rows:
            s,k=pair_of(j.row(n))
            self.index[n]=(s,k,(s+' '+title(self.owner.stores,s)+' '+k+' '+product(self.catalog,k)).casefold())
        self.change_filter()

    def reset_filter(self):
        self.drill=None
        with QSignalBlocker(self.search), QSignalBlocker(self.only), QSignalBlocker(self.issue):
            self.search.clear()
            self.only.setChecked(False)
            self.issue.setCurrentIndex(0)
        self.view.setCurrentIndex(0)
        self.update_range()

    def change_filter(self,*_):
        self.filter_wait.stop()
        if self.search.text()!=self.j.query or self.drill!=self.j.drill:
            self.persisted=-1
        query=self.search.text().casefold().split()
        def match(n):
            s,k,hay=self.index[n]
            return (not self.drill or (s,k)[self.drill[0]]==self.drill[1]) and all(t in hay for t in query)
        self.allowed=self.j.active.copy() if not query and not self.drill else {n for n in self.j.active if match(n)}
        self.marked.intersection_update(self.allowed)
        self.render()
        self.invalidate()

    def change_scale(self,i):
        self.j.scale=i
        self.persisted=-1
        self.view.setCurrentIndex(0)
        self.render()

    def change_issue(self,*_):
        self.marked.clear()
        self.view.setCurrentIndex(0)
        self.render()

    def change_view(self,index):
        self.stack.setCurrentIndex(int(index!=0))
        if index and self.review:
            analysis_table(self.matrix,self.review,index-1,self.owner.stores,self.catalog)
        elif index:
            self.matrix.show_rows(('正在更新测算',),[],lambda k:())
        self.selection()

    def drilldown(self,idx):
        key=self.matrix.rows.identities[idx.row()]
        mode=self.view.currentIndex()-1
        if mode not in (0,1):
            return
        self.drill=(mode,key)
        self.scale.setCurrentIndex(3)
        self.view.setCurrentIndex(0)
        self.change_filter()

    def render(self):
        if self.closed:
            return
        mode=self.j.scale
        part=self.issue_sets.get(self.issue.currentData(),None)
        ids=self.allowed if part is None else self.allowed&part
        if self.only.isChecked():
            ids={n for n in ids if self.j.dirty(n)}
        self.filtered=sorted(ids)
        members=defaultdict(list)
        for n in self.filtered:
            s,k,_=self.index[n]
            key=('全部',k,s,n)[mode]
            members[key].append(n)
        self.members=dict(members)
        simple=(len(self.j.rows)==1 and self.j.scale==3 and not self.j.source and not self.search.text()
                and not self.only.isChecked() and not self.drill and not self.submit_checked.isChecked())
        for w in (self.scale,self.search,self.only,self.reset_view,self.check_results,self.cancel_marks,self.submit_checked):
            w.setVisible(not simple and (w is not self.submit_checked or not self.j.source))
        if simple:
            self.explicit=False
        self.ticked={key for key,seq in members.items() if all(i in self.marked for i in seq)}
        editable=(5,6) if self.j.kind not in (STOP,RESUME,CLEAR) else ()
        self.table.show_rows(HEADERS,self.members,self.values,self.ticked,editable,self.patch)
        self.selection()

    def sort_value(self,key,c):
        if self.j.scale==3:
            if c==1:
                return self.index[key][1]
            if c in (5,6):
                return self.j.row(key).get(SIDES[c-5],'未改')
            if c==19:
                return self.index[key][0]
        return self.values(key)[c]

    def values(self,key):
        ids=self.members[key]
        j=self.j
        s,k,_=self.index[ids[0]]
        mode=j.scale
        names=title(self.owner.stores,s),product(self.catalog,k)
        name=('全部统一',names[1],names[0],names[0]+' / '+names[1])[mode]
        fields=[set() for _ in range(6)]
        for n in ids:
            r=j.row(n)
            pair=pair_of(r)
            base=j.basis.get(pair,())
            b=j.original(n)
            old=(b.get('minimum'),b.get('maximum')) if b else active_range(base,j.day)
            for f,v in zip(fields,(*old,r.get('minimum','未改'),r.get('maximum','未改'),
                                   self.issues.get(n,'待改' if j.dirty(n) else '—'),r.get('operation',j.kind))):
                if len(f)<2:
                    f.add(v)
            if all(len(f)==2 for f in fields):
                break
        a,b,x,y,status,op=(common(f,'清除' if i in (2,3) else '未设置') for i,f in enumerate(fields))
        row=j.row(ids[0])
        info=self.review['details'].get((s,k),{}) if self.review and len(ids)==1 else {}
        new=range_text(*info['new']) if info else '—'
        one=len(ids)==1
        return (name,k if mode==1 or one else '多款',len(ids),a,b,x,y,status,new,
                *(info.get(t) for t in ('position','transit','gap','cost')),
                describe(j.original(ids[0])) if one else '切到逐组合查看',row.get('reason',j.reason) if one else j.reason,
                row.get('start',j.start) if one else j.start,row.get('end',j.end) if one else j.end,
                op,ids[0] if one else '—',s if one or mode==2 else '多店')

    def changes(self):
        j=self.j
        if j.source:
            return self.allowed
        scope=self.allowed & self.marked if self.submit_checked.isChecked() else self.allowed
        if j.kind==ADJUST and (j.reason or j.name or j.start or j.end):
            return scope-j.withdrawn
        return j.edits.keys()&scope

    def change_submission(self,*_):
        self.persisted=-1
        self.invalidate()

    def checked(self):
        self.explicit=True
        self.persisted=-1
        self.selection()

    def selection(self):
        if not hasattr(self,'ticked'):
            return
        active={n for g in self.ticked for n in self.members[g]}
        changed=active!=self.marked
        self.marked=active
        if changed and self.submit_checked.isChecked():
            self.invalidate()
        count=len(active) if self.explicit else len(self.filtered)
        scope='勾选' if self.explicit else '当前全部'
        self.apply.setText(f'设置{scope} {count:,} 行' if len(self.j.rows)>1 else '填写至本行')
        self.upper.setText(f'清除上限 · {scope} {count:,} 行')
        self.lower.setText(f'清除下限 · {scope} {count:,} 行')
        writable=not self.view.currentIndex() and not self.resolving
        self.numbers.setEnabled(bool(count) and writable)
        if self.j.source:
            self.fix_btn.setEnabled(bool(active) and writable)
        self.scope_note.update_text(f'{len(self.j.stores):,} 店 × {len(self.j.skus):,} 款  ·  理论 {len(self.j.stores)*len(self.j.skus):,} 组  ·  '
                f'配置 {len(self.j.active):,} 行  ·  所见 {len(self.filtered):,}  ·  勾选 {len(active):,}  ·  资料待核 {self.j.unresolved:,}  ·  排除 {self.j.excluded:,}')
        if self.j.source:
            hint='按原表行修正。问题筛选只用于定位，整表有效后才能确认。'
        elif self.j.kind==TEMP:
            hint='新增临时规则并保留长期值。下限取大、上限取小，截止日含当天。'
        elif self.j.kind in (STOP,RESUME):
            hint='只办理已定位的原策略。需缩小提交范围请用「更多操作 → 移出勾选范围」。'
        else:
            hint='浅绿色列可双击或粘贴。清除上限会解除该条限制，上限 0 会停止新增补货。'
        self.guide.update_text(hint+('  批量只改勾选行。' if self.explicit else '  当前可批量设置全部所见行。')+
                               ('  当前下钻，点重置筛选返回。' if self.drill else ''))

    def uncheck(self):
        self.persisted=-1
        self.explicit=True
        self.marked.clear()
        self.render()
        if self.submit_checked.isChecked():
            self.invalidate()

    def select_all(self):
        self.persisted=-1
        self.explicit=True
        self.marked=set(self.filtered)
        self.render()
        if self.submit_checked.isChecked():
            self.invalidate()

    def patch(self,edits):
        updates={}
        try:
            for key,col,raw in edits:
                change=verify_fields(self.j,raw if col==5 else '',raw if col==6 else '')
                for n in self.members[key]:
                    updates.setdefault(n,{}).update(change)
            self.j.edit(updates,'编辑或粘贴数量')
        except ValueError as exc:
            return self.problem(exc)
        self.invalidate()
        m=self.table.rows
        if m.rowCount():
            m.dataChanged.emit(m.index(0,0),m.index(m.rowCount()-1,m.columnCount()-1))
        return True

    def uniform(self,side=None):
        try:
            updates=verify_fields(self.j,self.lo.text(),self.hi.text()) if not side else {
                side:'清除' if self.j.source else None}
            if self.filter_wait.isActive():
                self.change_filter()
                return self.problem('筛选范围刚刚更新，请确认行数后再设置。')
            ids=self.marked if self.explicit else self.filtered
            self.j.edit(dict.fromkeys(ids,updates),'批量设量')
        except ValueError as exc:
            return self.problem(exc)
        self.render()
        self.invalidate()

    def repair(self):
        ids=self.marked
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
        self.marked.clear()
        self.reset_filter()

    def undo(self,ids):
        if not ids:
            return self.problem('请先勾选待撤销的行。')
        self.j.undo(ids)
        self.marked.clear()
        self.reset_filter()

    def undo_checked(self):
        self.undo(set(self.marked))

    def undo_current(self):
        key=self.table.current()
        if self.j.scale!=3 or key is None:
            return self.problem('切到逐组合后，在需要撤销的那一行操作。')
        self.undo([key])

    def undo_all(self):
        if QMessageBox.question(self,'撤销待改量','撤销当前作业所有待改量和表内修正？正式策略不变。')==QMessageBox.StandardButton.Yes:
            self.undo(list(self.j.rows))

    def remove(self):
        if self.j.source:
            return self.problem('Excel 作业需整表核对。重复行请修正或回原表整理。')
        if not self.marked:
            return self.problem('请先勾选要移出的行。')
        self.j.active.difference_update(self.marked)
        self.j.renumber()
        self.j.rev+=1
        self.marked.clear()
        self.reset_filter()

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
        v.addLayout(row(button('返回',d.reject),button('重新纳入勾选组合',d.accept,True)))
        fit_dialog(d,830,470)
        if d.exec() and marked:
            self.j.active.update(marked)
            self.j.renumber()
            self.j.rev+=1
            self.reset_filter()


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
        if self.j.kind in (ADD,TEMP):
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
            self.reset_filter()

    def export_errors(self):
        if self.review and self.review['proposal']['notices']:
            self.owner.perform(lambda:self.owner.export('errors',self.review['proposal']['notices']))
        else:
            self.problem('当前没有已核对的问题清单。')

    def invalidate(self):
        self.worker.stop()
        self.review=None
        self.delay.stop()
        self.issues={}
        self.issue_sets={}
        self.table.rows.cache.clear()
        self.fin.update_text('测算待更新 · 未知库存和采购成本不计为 0' if self.changes() else '设置数量后自动测算，已知金额和待核分开统计')
        if self.view.currentIndex():
            self.matrix.show_rows(('测算待更新',),[],lambda k:())
        self.buttons()
        if not self.resolving and self.changes():
            self.delay.start()

    def recheck(self):
        self.j.day=today()
        self.previous={}
        self.invalidate()
        self.delay.stop()
        self.refresh()

    def buttons(self):
        keys=self.changes()
        j=self.j
        hidden=(len(j.rows.keys()-self.allowed-j.withdrawn) if j.kind==ADJUST and (j.reason or j.name or j.start or j.end)
                else len(j.edits.keys()-self.allowed) if not j.source else len(j.active-self.allowed))
        if self.submit_checked.isChecked():
            hidden=(len(j.rows.keys()-j.withdrawn) if j.kind==ADJUST and (j.reason or j.name or j.start or j.end)
                    else len(j.edits))-len(keys)
        report=self.review
        reason=''
        count=len(keys)
        if report:
            count=len({pair_of(c['values']) for c in report['proposal']['changes']})
        if self.resolving:
            reason='正在读取配置范围'
        elif j.day!=today():
            reason='原作业日期已变化，点重新测算按今天核对'
        elif not j.active:
            reason='请选择门店和商品，或将移出的行重新纳入'
        elif not keys:
            reason='请勾选要保存的待改行' if self.submit_checked.isChecked() else '请编辑数量或要调整的字段'
        elif j.source and hidden:
            reason='请重置筛选，完整核对导入表'
        elif j.kind in (ADD,TEMP) and not j.reason:
            reason='请填写经营原因'
        elif self.dates.currentIndex()==1 and (not j.start or not j.end):
            reason='请明确填写起止日期'
        elif self.dates.currentIndex()==2 and not j.start or self.dates.currentIndex()==3 and not j.end:
            reason='请补齐所选生效方式的日期'
        elif not report:
            reason='正在核对待改内容'
        elif report['issues']:
            reason=f"待修正 {len(report['issues']):,} 行 · "+next(iter(report['issues'].values()))
        elif not count:
            reason='与已有策略一致，无需生成版本'
        elif not j.operator:
            reason='请在右上填写本次维护人员'
        self.save.setEnabled(not self.busy and not reason)
        self.save.setText(f'核对并保存 {count:,} 组变更' if report and not report['issues'] else '核对并保存')
        self.problem(f'本次待核对 {len(keys):,} 行   ·   未纳入的待改 {hidden:,} 行，未纳入   ·   '+
                     (reason or '可保存 · 最终范围以本次核对清单为准'))

    def refresh(self):
        if self.closed or self.resolving or self.busy:
            return
        keys=tuple(sorted(self.changes()))
        if not keys:
            return self.buttons()
        j=self.j.snapshot()
        h=self.owner.host
        catalog=self.catalog
        args=(j,keys,self.owner.repo,self.owner.stores,catalog,self.inventory().copy(),
              h.loaded if h.job_day==j.day and not h.input_dirty else None,h.profile,stamp(h,catalog,j.day),self.previous)
        self.fin.update_text('正在后台核对数量、重叠与经营影响，可继续编辑')
        self.worker.submit(lambda cancel:run_review(*args,cancel))

    def on_review(self,r,error):
        if self.closed or self.busy:
            return
        if error:
            self.fin.update_text('本轮核对未完成，点重新测算')
            return self.problem(error)
        if r['key']!=(self.j.uid,self.j.rev) or r['stamp']!=stamp(self.owner.host,self.catalog,self.j.day):
            return self.invalidate()
        self.review=r
        self.previous=r['cache']
        self.issues=r['issues']
        self.issue_sets=r['groups']
        key=self.issue.currentData()
        with QSignalBlocker(self.issue):
            self.issue.clear()
            self.issue.addItem('全部行')
            for k,lines in self.issue_sets.items():
                self.issue.addItem(f'{k} {len(lines):,}',k)
            self.issue.setCurrentIndex(max(0,self.issue.findData(key)))
            self.issue.setVisible(bool(self.issue_sets))
        self.fin.update_text(summary(r))
        # Do not reset an active delegate when a late background calculation completes.
        m=self.table.rows
        m.cache.clear()
        if self.table.state()!=self.table.State.EditingState:
            if key:
                self.render()
            elif m.rowCount():
                m.dataChanged.emit(m.index(0,0),m.index(m.rowCount()-1,m.columnCount()-1))
        self.change_view(self.view.currentIndex())
        self.buttons()

    def confirm(self):
        if self.busy or not self.review or not self.save.isEnabled():
            return
        if self.filter_wait.isActive():
            return self.change_filter()
        frozen=self.review
        snapshot=self.j.snapshot()
        snapshot.only_marked=self.submit_checked.isChecked()
        snapshot.query=self.search.text()
        snapshot.drill=self.drill
        snapshot.marks=tuple(self.marked)
        if tuple(sorted(self.changes()))!=frozen['keys'] or stamp(self.owner.host,self.catalog,self.j.day)!=frozen['stamp']:
            return self.invalidate()
        self.busy=True
        self.save.setEnabled(False)
        done=False
        try:
            d=Confirmation(self,snapshot,frozen)
            if not d.exec():
                return
            if (self.review is not frozen or self.j.rev!=snapshot.rev or
                stamp(self.owner.host,self.catalog,self.j.day)!=frozen['stamp']):
                raise ValueError('核对依据已变化，请重新核对。')
            saved,kept=run(self,commit,(snapshot,frozen,self.owner.repo,self.owner.manager.cache,
                  self.owner.stores,snapshot.operator),'保存商品经营策略',cancellable=False)
            counts=Counter(p['action'] for p in saved)
            self.owner.operator=snapshot.operator
            self.owner.receipt='已保存 '+str(len(saved))+' 条 · '+'  '.join(f'{k} {v}' for k,v in counts.items())
            if kept:
                self.owner.receipt+=' · 其余待改已保留，可恢复草稿'
            self.owner.receipt+=' · 回执 '+frozen['token'][:10]
            self.owner.host.__dict__.pop('_product_holding_scope_cache',None)
            self.owner.host.daily_desk.schedule()
            done=True
            self.accept()
        except Exception as exc:
            self.busy=False
            self.invalidate()
            self.problem('保存未确认，请核对当前记录。'+str(exc))
        finally:
            if self.busy and not done:
                self.busy=False
                self.buttons()
                if self.review is None:
                    self.invalidate()

    def store(self):
        if self.resolving or self.busy:
            return self.problem('当前范围正在核对，请稍后保存草稿。')
        try:
            if self.filter_wait.isActive():
                self.change_filter()
            self.j.only_marked=self.submit_checked.isChecked()
            self.j.query=self.search.text()
            self.j.drill=self.drill
            self.j.marks=tuple(self.marked)
            self.j.disk=run(self,save_job,(self.owner.repo,self.j.snapshot()),'保存本次草稿')
            self.persisted=self.j.rev
            self.problem('草稿已保存 · '+self.j.uid[:8]+' · 不参与补货')
            return True
        except Exception as e:
            return self.problem(e)

    def back(self):
        if self.store():
            self.done(QDialog.DialogCode.Rejected)

    def discard(self):
        if self.busy:
            return
        if QMessageBox.question(self,'放弃配置作业','放弃这次作业及已存草稿？正式策略不变。')==QMessageBox.StandardButton.Yes:
            try:
                abandon(self.owner.repo,self.j)
                self.done(QDialog.DialogCode.Rejected)
            except ValueError as exc:
                self.problem(exc)

    def reject(self):
        if self.busy:
            return
        if self.persisted!=self.j.rev and (self.j.rows or self.j.reason or self.j.source or self.j.stores or self.j.skus):
            return self.back()
        super().reject()

    def done(self,result):
        self.closed=True
        for work in (self.delay,self.worker,self.filter_wait,self.resolver):
            work.stop()
        super().done(result)
