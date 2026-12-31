"""Lifecycle actions are explicit. A visible row is never an implicit selection."""
from contextlib import ExitStack
from functools import partial
from decimal import Decimal
from PySide6.QtCore import Qt,QDate,QTimer
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QFileDialog,QTextBrowser,QDateEdit,
                               QCheckBox,QWidget,QMessageBox,QInputDialog)
from configuration_ui import fit_dialog
from business_ui import run
from daily_desk import row
from strategy_tables import Table,PageBar,edit,choice,title
from ui_controls import button,label
from product_strategy_ui import roster
from strategy_analysis import roster_proof
from strategy_box import basis
from strategy_box_ui import capture
from strategy_plan_sheet import export
from work_repository import today,Conflict
import strategy_lifecycle as life
import strategy_plan as plan
import product_strategies as rules

DETAIL=('门店','商品','办理结果','原下限 / 上限','拟下限 / 上限','保障缺口变化','按售价估值变化（元）',
        '保留的策略与限制','原配置','冲突对照','门店编码','商品编码','原策略身份','测算依据')
PAGES=('回收站','预约退出','批次撤销','操作回执')


def show(value):
    return '未知' if value is None else str(value)


def values(m,r):
    return (title(m.stores,r['store']),r['product'],('跳过 · '+r['issue'] if r['issue'] else r['note']),
            r['before'],r['after'],show(r['qty']),show(r['value']),r['remaining'],r['original'],
            r['competing'],r['store'],r['sku'],r['ids'],r['evidence'])


def save_table(parent,name,headers,items):
    path,_=QFileDialog.getSaveFileName(parent,'导出核对明细',name+'.xlsx','Excel (*.xlsx)')
    if path:
        run(parent,export,(path,headers,items),'写入全部明细并校验')
        parent.hint.setText('已导出至 '+path)


def info_text(text,headline=False):
    w=label(str(text),'consoleHeading' if headline else '')
    w.setTextFormat(Qt.TextFormat.PlainText)
    w.setWordWrap(True)
    return w


def section(layout):
    box=QWidget()
    layout.setContentsMargins(0,0,0,0)
    box.setLayout(layout)
    return box


def validate(m):
    if m.life_tenant!=life.binding(m.repo.path):raise Conflict('企业已切换，请先刷新当前策略')
    if m.host.readonly:raise ValueError('只读工作台不能变更策略')
    if m.day!=today():raise ValueError('历史和未来业务日只供查看，请切回今天再办理')
    if not m.browsable or m.mode==2:raise ValueError('请在当前策略读取后再办理')


def refresh(m,result):
    m.receipt=result['action']+'已保存 · '+result['summary']+' · 回执 '+result['id'][:8]
    m.operator=result['options']['actor']
    m.host.__dict__.pop('_product_holding_scope_cache',None)
    m.ticked.clear()
    m.reload()


def from_current(m,hub=None):
    validate(m)
    if hub:
        keys=hub.selected()
        rows=[r for k in keys for r in m.effective.get(k,())]
        outside=len(hub.marked-set(hub.visible))
    else:
        if m.search_wait.isActive():m.render()
        rows=[r for key,items in m.lookup.items() if key in m.ticked for r in items if m.life_matches(r)]
        outside=len(m.ticked-m.lookup.keys())
    if not rows:raise ValueError('请勾选本次要办的店品。可先筛选，再点「勾选筛选结果」选中全部页。')
    dlg=Review(m,hub or m,rows,outside=outside)
    if dlg.exec():
        if hub:hub.accept()
        refresh(m,dlg.receipt)


def view_archive(m):
    desk=Library(m)
    if desk.exec():refresh(m,desk.receipt)


def cleanup(parent,m,kind,chosen):
    validate(m)
    if not chosen:raise ValueError('请勾选需要删除的未提交草稿')
    who,ok=QInputDialog.getText(parent,'仅清理未提交草稿',
            f'将清理 {len(chosen)} 份勾选草稿，无法从策略回收站恢复。关联回执、原件和已提交内容保留。\n请填写经办人以确认',
            text=m.operator)
    if not ok:return
    tenant=life.binding(m.repo.path)
    return run(parent,life.clean_drafts,(m.repo,kind,chosen,tenant,who.strip()),'核实引用并清理草稿')


class Review(QDialog):
    def __init__(self,m,parent,records,*,action=life.DELETE,outside=0,batch=None):
        super().__init__(parent)
        self.m,self.action,self.batch=m,action,batch
        self.records,self.outside=records,outside
        self.day=m.day
        self.merchant=life.binding(m.repo.path)
        self.groups=plan.groups((v for group in m.effective.values() for v in group),self.day)
        self.result=self.receipt=None
        self.confirming=False
        self.setObjectName('lifeReview')
        self.setWindowTitle(action+' · 确认影响范围')
        self.layout_root=body=QVBoxLayout(self)
        self.summary=info_text('先核对范围，预览不会写入正式策略。',True)
        self.hint=info_text('')
        body.addWidget(self.summary)
        normal=action==life.DELETE
        self.method=choice([action]+([life.CLEAR,life.FOLLOW,life.END] if normal else []))
        self.scope=choice(['只办勾选的原记录','所选店品全部约束（含停用、到期及未来）','删除整项常态（含筛选外成员）'])
        self.scope.setVisible(normal)
        self.side=choice(['仅下限','仅上限'])
        self.target=choice([])
        self.target.addItem('解除成员约束','')
        self.whole=choice([])
        self.whole.addItem('请选择整项常态','')
        self.events=choice([])
        self.events.addItem('选择要结束的临时安排','')
        self.events.addItem('结束本次范围全部未结束安排','*')
        self.single=choice([])
        self.single.addItem('请选具体原记录','')
        multiple=normal and m.mode==0 and len(records)>1 and len({life.pair(r) for r in records})==1
        self.single.setVisible(multiple)
        selected_groups={}
        events={}
        if not batch:
            for r in records:
                if multiple:self.single.addItem(life.title(r),r['id'])
                if g:=r.get('managed'):
                    selected_groups[g['gid']]=g
                    for e in g['events']:
                        if e['end']>=self.day:events[e['id']]=e
        for gid,g in self.groups.items():
            text=f"{g['label']} · {len(g['members'])} 组 · {gid[:8]}"
            self.target.addItem('转入 '+text,gid)
            if gid in selected_groups:self.whole.addItem(text,gid)
        if self.whole.count()==2:self.whole.setCurrentIndex(1)
        for eid,e in events.items():self.events.addItem(f"{e['label']} · {e['start']} 至 {e['end']}",eid)
        self.when=choice(['确认后退出','预约退出日期'])
        self.on=QDateEdit(QDate.fromString(self.day,'yyyy-MM-dd').addDays(1))
        self.on.setCalendarPopup(True)
        self.on.setDisplayFormat('yyyy-MM-dd')
        self.on.setMinimumDate(self.on.date())
        self.on.setMaximumDate(QDate(9999,12,30))
        self.when.setVisible(normal)
        self.own=choice(['独立调整待核','随成员一并舍弃','转移并保留独立值'])
        self.related=choice(['跳过关联安排','明确一并结束临时及未来','保留原临时安排'])
        self.replace=QCheckBox('核对差异后，允许替换冲突项并采用现行常态')
        self.replace.setVisible(action==life.RESTORE)
        body.addLayout(row(self.method,self.scope,self.single,self.side,self.events,self.whole,self.target,
                           self.when,self.on,None))
        self.relations=section(row(self.own,self.related,self.replace,None))
        body.addWidget(self.relations)
        self.who=edit('经办人')
        self.who.setMaximumWidth(185)
        self.who.setText(m.operator)
        self.why=edit('本次办理原因')
        self.why.setText({life.DELETE:'不再执行原限制',life.UNDO:'撤销错误操作',life.CANCEL:'取消原预约',
                          life.RESTORE:'恢复原配置'}.get(action,''))
        self.check=button('预览影响',lambda:m.perform(self.build),True)
        body.addLayout(row(label('经办人'),self.who,label('原因'),self.why,self.check))
        body.addWidget(self.hint)
        self.table=Table(self)
        self.table.setObjectName('lifecycleImpact')
        self.table.selectionModel().currentChanged.connect(self.focus_row)
        body.addWidget(self.table,1)
        body.addWidget(PageBar(self.table))
        self.info=QTextBrowser()
        self.info.setMinimumHeight(60)
        self.info.setMaximumHeight(94)
        body.addWidget(self.info)
        self.totals=info_text('')
        body.addWidget(self.totals)
        self.partial=QCheckBox('跳过未核项，仅确认可办理范围')
        self.release=QCheckBox('确认解除停补，可能恢复补货')
        self.expanded=QCheckBox('已核对扩大的范围和所有关联项')
        self.submit=button('确认办理',lambda:m.perform(self.commit),True)
        self.submit.setAutoDefault(False)
        self.download=button('导出影响明细',lambda:m.perform(self.export))
        body.addLayout(row(self.partial,self.release,self.expanded,None))
        body.addLayout(row(self.download,None,button('取消',self.reject),self.submit))
        self.multiple=multiple
        self.initial=[life.pick(r) for r in records] if not batch else life.undo_picks(m.repo,batch)
        self.combinations=set(x[:2] for x in self.initial)
        if not self.initial:raise ValueError('此批没有可对应的原始写入记录')
        self.by_id={r['id']:r for r in records}
        self.simple=(normal and len(records)==1 and not records[0].get('managed') and
                     not records[0].get('end') and records[0]['start']<=self.day and
                     not life._release(records[0],self.day) and len(m.ledger.get(life.pair(records[0]),()))==1)
        for ctl in (self.method,self.scope,self.single,self.side,self.events,self.whole,self.target,self.when,
                    self.own,self.related):
            ctl.currentIndexChanged.connect(self.configure)
        self.on.dateChanged.connect(self.configure)
        self.replace.toggled.connect(self.configure)
        self.who.textChanged.connect(self.invalidate)
        self.why.textChanged.connect(self.invalidate)
        for ctl in (self.release,self.partial,self.expanded):ctl.toggled.connect(self.ready)
        self.configure()
        fit_dialog(self,1270,725)

    def configure(self,*_):
        op=self.method.currentText()
        delete=op==life.DELETE
        whole=delete and self.scope.currentIndex()==2
        transfer=whole and bool(self.target.currentData())
        self.scope.setVisible(delete)
        self.side.setVisible(op in (life.CLEAR,life.FOLLOW))
        self.single.setVisible(self.multiple and (not delete or not self.scope.currentIndex()))
        self.whole.setVisible(whole)
        self.target.setVisible(whole)
        self.when.setVisible(delete and not transfer)
        self.on.setVisible(delete and not transfer and self.when.currentIndex()==1)
        self.events.setVisible(op==life.END)
        linked=op in (life.DELETE,life.UNDO,life.RESTORE) and not self.quick()
        self.own.setVisible(linked)
        self.related.setVisible(linked)
        self.relations.setVisible(linked)
        self.own.model().item(2).setEnabled(transfer)
        self.related.model().item(2).setEnabled(transfer or op in (life.RESTORE,life.UNDO))
        if not transfer and self.own.currentIndex()==2:self.own.setCurrentIndex(0)
        if not (transfer or op in (life.RESTORE,life.UNDO)) and self.related.currentIndex()==2:self.related.setCurrentIndex(0)
        self.invalidate()

    def scope_selection(self):
        mode=self.scope.currentIndex() if self.method.currentText()==life.DELETE else 0
        source=self.initial
        if mode==1:
            source=[life.pick(r) for k in sorted(self.combinations) for r in self.m.ledger.get(k,()) if not r.get('closed_by')]
        elif mode==2:
            gid=self.whole.currentData()
            source=[life.pick(r) for k in sorted(self.groups.get(gid,{}).get('members',()))
                    for r in self.m.effective[k] if r.get('managed',{}).get('gid')==gid]
        elif self.multiple:
            source=[x for x in self.initial if x[2]==self.single.currentData()]
        return source

    def invalidate(self,*_):
        had=self.result is not None
        self.result=None
        self.download.setEnabled(False)
        for ctl in (self.release,self.partial,self.expanded):
            ctl.setChecked(False)
            ctl.hide()
        if not had and self.sender() in (self.who,self.why):
            self.ready()
            return
        self.picks=self.scope_selection()
        op=self.method.currentText()
        broad=op==life.DELETE and self.scope.currentIndex()!=0
        self.summary.setText(f"{op} · {len({x[:2] for x in self.picks}):,} 组 / {len(self.picks):,} 条"
                             +(' · 已扩大至指定范围，须确认' if broad else f' · 筛选外 {self.outside:,} 项不带入'))
        self.hint.setText({
            life.DELETE:'删除后可能恢复日常补货。上限 0 才是停补。历史记录与已冻结作业保留。',
            life.CANCEL:'取消后继续按原有效期执行。已到退出日期请从回收站恢复。',
            life.UNDO:'只撤销有原始证据的写入。后续变更、身份或版本不符会单列。',
            life.RESTORE:'恢复从确认时起生效。停用或已到期的记录保留原状态。冲突默认保留现行安排。',
            life.FOLLOW:'删除指定侧的独立值，恢复跟随常态。临时替代仍按原安排执行。',
            life.END:'只结束指定临时安排，保留常态和独立设置。',
            life.CLEAR:'仅清除指定侧，另一侧、版本历史与策略身份保留。'}[op])
        self.info.clear()
        self.totals.setText('请先选具体的原记录或常态。' if not self.picks else '正式保存前可取消。影响预览仅使用本地资料。')
        self.table.show_rows(('门店','商品','策略名称','下限 / 上限（原件）','状态','门店编码','商品编码','原策略身份','版本'),
                             self.picks,self.initial_values)
        if self.picks:self.table.setCurrentIndex(self.table.rows.index(0,0))
        self.ready()

    def initial_values(self,x):
        s,k,i,v=x
        p=self.by_id.get(i) or next((r for r in self.m.ledger.get((s,k),()) if r['id']==i),None)
        return (title(self.m.stores,s),(p or {}).get('product',k),(p or {}).get('name','原批次'),
                rules.range_text(p['minimum'],p['maximum']) if p else '依原版本核对',
                rules.status(p,self.day) if p else '待核',s,k,i,v)

    def options(self):
        op=self.method.currentText()
        mode=self.scope.currentIndex() if op==life.DELETE else 0
        transfer=self.target.currentData() if mode==2 else ''
        return dict(action=op,reason=self.why.text().strip(),actor=self.who.text().strip(),tenant=self.merchant,
                    on=self.on.text() if op==life.DELETE and not transfer and self.when.currentIndex() else self.day,
                    all_pair=mode==1,gid=self.whole.currentData() if mode==2 else '',target=transfer,
                    related=[life.KEEP,life.DROP,life.RETAIN][self.related.currentIndex()],
                    own=['','舍弃','保留'][self.own.currentIndex()],event=self.events.currentData() or '',
                    side=plan.SIDES[self.side.currentIndex()],replace=self.replace.isChecked(),batch=self.batch)

    def execute(self,writing):
        from app_defaults import WAREHOUSES
        from catalog_write_lock import acquire
        m=self.m
        validate(m)
        opts=self.options()
        picks=list(self.picks)
        if not picks:raise ValueError('请选择要办理的具体策略')
        pairs=list(dict.fromkeys(x[:2] for x in picks))
        shops={s for s,k in pairs}
        cat=m.manager.data
        source=capture(m,m.day,shops) if cat else None
        checked=self.result
        release=self.release.isChecked()
        partial=self.partial.isChecked()
        def worker(progress,cancel):
            stores=roster(m.repo.path)
            if roster_proof(stores,shops)!=roster_proof(m.stores,shops):
                raise Conflict('门店档案已变化，请刷新后重新选择')
            if opts['tenant']!=life.binding(m.repo.path):raise Conflict('企业已切换，请重新打开')
            facts={}
            if cat:
                try:
                    facts=basis(source,pairs,cat,progress,cancel)
                except (KeyError,OSError,ValueError,ArithmeticError) as exc:
                    facts={key:dict(issue='本地资料待核 · '+str(exc)[:80]) for key in pairs}
            products=cat.validation(k for s,k in pairs) if cat else {}
            if not writing:
                return life.preview(m.repo,picks,opts,facts,products,stores,progress,cancel)
            from store_history import write_scope
            with write_scope(m.repo.path,cancel), ExitStack() as locks:
                if roster_proof(roster(m.repo.path),shops)!=roster_proof(stores,shops):
                    raise Conflict('门店档案已变化，请刷新后重新选择')
                needs_catalog=opts['action'] in (life.FOLLOW,life.END,life.RESTORE,life.UNDO) or opts['target']
                if cat and needs_catalog:
                    cache=m.manager.cache
                    for wh in WAREHOUSES:locks.enter_context(acquire(cache.repository.folder,wh,cancel))
                    if cache.signatures()!=cat.signatures:raise Conflict('仓档已变化，请重新核对')
                return life.commit(m.repo,checked,facts,products,stores,progress,cancel,release=release,partial=partial)
        return run(self,worker,(),'核实原版本并保存' if writing else '核对影响及剩余限制')

    def build(self):
        self.invalidate()
        result=self.result=self.execute(False)
        rows=result['rows']
        self.summary.setText(f"拟办理 {result['count']:,} 组 / {result['changed']:,} 条 · 跳过 {result['skipped']:,} 组"
                             +f" · {result['options']['on']} 生效 · {self.action_label()}")
        self.table.show_rows(DETAIL,range(len(rows)),lambda i:values(self.m,rows[i]))
        self.table.setCurrentIndex(self.table.rows.index(0,0))
        known=[r['qty'] for r in rows if r['changes'] and r['qty'] is not None]
        priced=[Decimal(r['value']) for r in rows if r['changes'] and r['value'] is not None]
        total=result['count']
        self.totals.setText('已核保障缺口变化 '+(f'{sum(known):+,} 件' if known else '未知')+
                f'（{len(known):,}/{total:,} 组） · 按售价估值变化 '+
                (f'{sum(priced):+,.2f} 元' if priced else '未知')+
                f'（{len(priced):,}/{total:,} 组） · 仅比较下限和库存位置，实际补货以新计算为准。')
        self.download.setEnabled(True)
        self.partial.setVisible(bool(result['skipped'] and total))
        self.release.setVisible(bool(result['stop']))
        opts=result['options']
        self.expanded.setVisible(bool(opts['all_pair'] or opts['gid'] or opts['replace'] or
                                     (opts['action']==life.DELETE and self.m.mode==0 and
                                      len(self.picks)>len(self.combinations))))
        self.focus_row()
        self.ready()

    def focus_row(self,*_):
        key=self.table.current()
        if key is None:return
        if self.result:
            r=self.result['rows'][key]
            self.info.setPlainText('原配置　'+r['original']+'　'+r['ids']+
                '\n'+(r['issue'] or r['note'])+'　'+r['competing']+'\n保留　'+r['remaining'])
        else:
            self.info.setPlainText(' · '.join(str(x) for x in self.initial_values(key)))

    def quick(self):
        return (self.simple and self.method.currentText()==life.DELETE and not self.when.currentIndex()
                and not self.scope.currentIndex())

    def action_label(self):
        if self.result:
            opts=self.result['options']
            if opts['target']:return '删除并转移'
            if opts['on']>self.day:return '预约退出'
        return self.method.currentText()

    def ready(self,*_):
        reviewed=bool(self.result and self.result['count'])
        checked=all(c.isHidden() or c.isChecked() for c in (self.partial,self.release,self.expanded))
        quick=not self.result and self.quick()
        self.submit.setText('确认删除这条策略' if quick else
            '确认'+self.action_label()+
            (f" {self.result['count']:,} 组" if reviewed else ''))
        self.submit.setEnabled(bool(not self.receipt and not self.confirming and checked and (quick or reviewed)
                               and self.who.text().strip() and self.why.text().strip()))

    def commit(self):
        if self.confirming or self.receipt or not self.submit.isEnabled():return
        # run() has a nested Qt loop even for a single-row check. Close the
        # gate *before* entering that loop, not just before the SQL write.
        self.confirming=True
        self.ready()
        try:
            if self.quick() and not self.result:self.build()
            if not self.result or not self.result['count'] or any(
                    not c.isHidden() and not c.isChecked() for c in (self.release,self.partial,self.expanded)):
                return
            checked=self.result
            try:
                self.receipt=self.execute(True)
            except Exception:
                # Local ambiguous commit: read this token only. Never replay a write.
                self.receipt=life.receipt(self.m.repo,checked['options']['uid'])
                if not self.receipt:raise
        finally:
            self.confirming=False
            self.ready()
        self.accept()

    def export(self):
        review=self.result
        if not review:return
        keys=('处理方式','生效日期','经办人','原因','核对编号','解除停补')
        opts=review['options']
        data=[values(self.m,r)+(self.action_label(),opts['on'],opts['actor'],opts['reason'],opts['uid'],'是' if r['release'] else '否')
              for r in review['rows']]
        save_table(self,'策略影响预览',DETAIL+keys,data)


class Library(QDialog):
    def __init__(self,m):
        super().__init__(m)
        self.setObjectName('lifeLibrary')
        self.setWindowTitle('策略回收站、预约与批次撤销')
        self.m=m
        self.receipt=None
        body=QVBoxLayout(self)
        self.page=choice(PAGES)
        self.search=edit('关键词可组合，按经办人、门店、商品、策略、原因或批次查找')
        self.start=edit('起始 yyyy-mm-dd')
        self.end=edit('截止 yyyy-mm-dd')
        for x in (self.start,self.end):x.setMaximumWidth(155)
        self.hint=info_text('')
        body.addLayout(row(self.page,self.search,self.start,self.end,button('刷新',self.safe(self.load))))
        body.addWidget(self.hint)
        self.marked=set()
        self.summary=info_text('')
        self.mark=button('勾选筛选结果',partial(self.toggle,True))
        self.clear=button('取消勾选',partial(self.toggle,False))
        body.addLayout(row(self.summary,None,self.mark,self.clear))
        self.table=Table(self)
        self.table.setObjectName('lifeArchive')
        body.addWidget(self.table,1)
        body.addWidget(PageBar(self.table))
        self.info=QTextBrowser()
        self.info.setMaximumHeight(125)
        body.addWidget(self.info)
        self.open=button('预览恢复',self.safe(self.handle),True)
        self.history=button('原记录历史',self.safe(self.show_history))
        body.addLayout(row(self.history,button('导出筛选结果',self.safe(self.export)),None,button('返回',self.reject),self.open))
        self.table.selectionModel().currentChanged.connect(self.describe)
        self.table.rows.checkedChanged.connect(self.count)
        self.table.rows.modelReset.connect(self.describe)
        self.page.currentIndexChanged.connect(self.safe(self.load))
        self.wait=QTimer(self)
        self.wait.setInterval(160)
        self.wait.setSingleShot(True)
        self.wait.timeout.connect(self.render)
        for x in (self.start,self.end,self.search):x.textChanged.connect(lambda *_:self.wait.start())
        self.load()
        fit_dialog(self,1220,660)

    def safe(self,f):
        return lambda *_:self.m.perform(f)

    def load(self):
        self.wait.stop()
        which=self.page.currentText()
        self.open.setEnabled(False)
        self.entry=which
        self.marked.clear()
        self.records=[]
        self.render()
        def read(progress,cancel):
            return life.library(self.m.repo,which)
        self.records=run(self,read,(),'读取本机归档及原始批次')
        self.hint.setText({
            '回收站':'按退出日期查找。恢复从确认时生效，保留原状态与有效期。整项转移或独立调整请到「批次撤销」。',
            '预约退出':'按退出生效日期查找。预约当日开始不再执行，生效前可勾选取消。',
            '批次撤销':'按原操作日期查找。选择一批预览，新增才删除，修改按原版本还原。后续已改的单列待核。',
            '操作回执':'只读办理凭据。按确认日期查找，选择一行查看当时的影响、未办理项和原因。'}[which])
        self.render()

    def toggle(self,take):
        if self.wait.isActive():self.render()
        if take:self.marked.update(self.keys)
        else:self.marked.clear()
        self.render()

    def cols(self,i):
        v=self.records[i]
        if self.entries:
            h=v['retirement']
            return (h['on'],v['operator'],title(self.m.stores,v['store']),v['product'],v['name'],
                    rules.range_text(v['minimum'],v['maximum']),h['reason'],v['store'],v['sku'],v['id'],
                    (v.get('managed') or {}).get('gid',''),h['batch'],v['saved'],v['revision']-1,
                    v['start'],v['end'] or '长期','启用' if v['enabled'] else '停用',
                    life.arrangement(v,self.m.day))
        kind,uid,at,actor,op,n,note=v
        return (at,actor,op,n,note,uid)

    def render(self,*_):
        self.wait.stop()
        self.entries=self.entry in PAGES[:2]
        self.headers=(('生效退出日','操作人','门店','商品','策略名称','原下限 / 上限','原因','门店编码','商品编码',
                       '策略身份','常态编号','批次','确认时间','原版本','原生效日','原截止日','原状态','归属与独立设置')
                      if self.entries else ('确认时间','经办人','操作','涉及记录','说明 / 原件','批次编号'))
        for btn in (self.mark,self.clear,self.history):btn.setVisible(self.entries)
        self.open.setText(['预览恢复','预览取消预约','预览撤销本批','查看办理明细'][PAGES.index(self.entry)])
        terms=self.search.text().casefold().split()
        begin,end=self.start.text().strip(),self.end.text().strip()
        def matches(i):
            v=self.cols(i)
            if (begin and v[0][:10]<begin) or (end and v[0][:10]>end):return False
            if not terms:return True
            text=' '.join(str(x) for x in v).casefold()
            return all(t in text for t in terms)
        self.keys=[i for i in range(len(self.records)) if matches(i)]
        self.info.clear()
        self.table.show_rows(self.headers,self.keys,self.cols,self.marked if self.entries else None)
        if self.keys:self.table.setCurrentIndex(self.table.rows.index(0,0))
        self.count()

    def count(self,*_):
        checked=len(self.marked.intersection(self.keys))
        self.summary.setText(f'当前 {len(self.keys):,} 条'+
            (f' · 本次勾选 {checked:,} 条 · 筛选外 {len(self.marked)-checked:,} 条不带入' if self.entries else ' · 按高亮批次办理'))
        self.open.setEnabled(bool(checked if self.entries else self.keys))

    def describe(self,*_):
        key=self.table.current()
        if key is None:return
        self.info.setPlainText('   '.join(f'{k} {v}' for k,v in zip(self.headers,self.cols(key)) if v!=''))

    def show_history(self):
        key=self.table.current()
        if key is not None:self.m.history(self.records[key]['id'])

    def export(self):
        if self.wait.isActive():self.render()
        save_table(self,self.entry,self.headers,[self.cols(i) for i in self.keys])

    def handle(self):
        if self.wait.isActive():
            self.render()
            if not self.entries:return
        key=self.table.current()
        if self.entry=='操作回执' and key is not None:
            record=life.receipt(self.m.repo,self.records[key][1])
            if not record:raise Conflict('没有找到本企业对应的回执')
            detail=QDialog(self)
            detail.setWindowTitle('已办理 · '+record['action'])
            body=QVBoxLayout(detail)
            body.addWidget(info_text(record['summary']))
            table=Table(detail)
            body.addWidget(table,1)
            body.addWidget(PageBar(table))
            table.show_rows(DETAIL,range(len(record['rows'])),lambda i:values(self.m,record['rows'][i]))
            detail.hint=info_text(record['id'])
            body.addWidget(detail.hint)
            body.addLayout(row(button('导出本批明细',self.safe(lambda:save_table(detail,'办理回执',DETAIL,
                               [values(self.m,r) for r in record['rows']]))),None,button('返回',detail.reject)))
            fit_dialog(detail,1170,610)
            detail.exec()
            return
        validate(self.m)
        if self.entries:
            rows=[self.records[i] for i in self.keys if i in self.marked]
            if not rows:raise ValueError('请勾选要办理的行')
            v=Review(self.m,self,rows,action=life.RESTORE if self.entry=='回收站' else life.CANCEL,
                     outside=len(self.marked)-len(rows))
        elif key is not None:
            v=Review(self.m,self,[],action=life.UNDO,batch=self.records[key][:2])
        else:return
        if v.exec():
            self.receipt=v.receipt
            self.accept()
