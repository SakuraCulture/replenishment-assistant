"""Exact-pair member navigation and a separate, explicit confirmation domain."""
from functools import partial
import pack_limits as pack
from PySide6.QtWidgets import QDialog,QVBoxLayout,QCheckBox,QFileDialog,QTextBrowser,QWidget
from PySide6.QtCore import QSignalBlocker,QDate
from PySide6.QtWidgets import QDateEdit
from business_ui import run
from configuration_ui import fit_dialog
from daily_desk import row
from product_catalog_picker import Picker
from product_strategy_batch import read_scope
from product_strategy_editor import StorePicker
from replenishment_plans import Repository
from strategy_attainment import local_identity
from strategy_box import basis
from strategy_box_ui import capture
from strategy_tables import Table,PageBar,edit,choice,title,fmt,amount,product
from ui_controls import button,label
from work_repository import today,Conflict
import strategy_plan as p
import strategy_plan_sheet as sheets
import product_strategies as rules


def open_hub(owner,*,selection=None,one_box=False):
    if owner.mode or not owner.browsable or not owner.manager.data:
        raise ValueError('请等待有效策略与仓资料就绪')
    if owner.day!=today():raise ValueError('历史只查原版本。请切回今天后办理')
    dialog=Hub(owner,selection,one_box)
    if dialog.exec():
        owner.host.__dict__.pop('_product_holding_scope_cache',None)
        owner.reload()
        return True
    return False


def text_range(bounds):
    return ' / '.join('未设' if x is None else fmt(x) for x in bounds)


def owner_text(entry):
    if not entry:return p.DEFAULT
    plan=entry.get('managed')
    return p.LEGACY if not plan else f"{plan['label']} V{plan['version']}"


def about(member,day):
    if not member:return '按日常模型，没有常态归属'
    g=member.get('managed')
    if not g:return f"沿用原规则 · {member['name']} · {member['reason']} · {member['id']}"
    event=p.current(g,day)
    t=[f"{owner_text(member)}   加入于 {g['joined']}   {g['join_reason']}   常态编号 {g['gid']}"]
    for side,name in zip(p.SIDES,('下限','上限')):
        v=g['base'].get(side)
        decision=f'独立 {p.display(g["own"][side])}' if side in g['own'] else '跟随'
        if event and side in event['terms']:decision+=f"   本期替代 {p.display(event['terms'][side])}"
        t.append(f"{name}   常态 {p.display(v)}   {decision}")
    for event in g['events']:
        if event['end']>=day:
            t.append(f"{event['label']}   {event['start']} 至 {event['end']}（含）   次日恢复当时常态和独立值")
    t.append(f"批准时 {member['supply']} · 出库 {member['pack_step']} · {member['reason']} · {member['id']}")
    return '\n'.join(t)


def named(groups):
    return [(f"{v['label']} V{v['version']} · {len(v['members'])} 组 · {k[:8]}",k) for k,v in groups.items()]


class Hub(QDialog):
    def __init__(self,m,selected=None,one_box=False):
        super().__init__(m)
        self.setWindowTitle('批量设置上下限 · 常态归属与店品执行')
        self.setObjectName('planHub')
        self.m,self.day,self.cat=m,m.day,m.manager.data
        self.one_box=one_box
        self.tenant=local_identity(m.repo.path)[0]
        self.ledger=m.ledger
        self.active={pair:v[0] for pair,v in m.effective.items()}
        self.groups=p.groups(self.active.values(),m.day)
        self.marked=set(m.ticked & m.lookup.keys() if selected is None else selected)
        self.keys=set(self.active) if selected is None else set(selected)
        self.focus=None
        self.scope={}
        self.extra={}
        self.proofs={}
        self.theory=None
        body=QVBoxLayout(self)
        self.find=edit('门店、商品、策略名称或编码')
        self.filter=choice(['全部常态','沿用原规则','按日常模型'])
        for name,k in named(self.groups):self.filter.addItem(name,k)
        self.exec_filter=choice(['全部执行','有独立值','临时执行中','有临时安排','仅看勾选'])
        for name in sorted({x['label'] for r in self.active.values() for x in r.get('managed',{}).get('events',())}):
            self.exec_filter.addItem('执行 · '+name,name)
        self.packing=choice(['全部出库方式','单件','箱规品','小数步长','箱规变化','换仓','首次无基准'])
        self.packing.currentIndexChanged.connect(self.refresh)
        self.price_floor,self.step_floor,self.value_floor=(edit(t) for t in ('基本售价 ≥','出库量 ≥','单箱货值 ≥'))
        for c in (self.price_floor,self.step_floor,self.value_floor):
            c.setMaximumWidth(136)
            c.returnPressed.connect(self.refresh)
        body.addLayout(row(self.packing,self.price_floor,self.step_floor,self.value_floor,
            button('按实际仓筛选',self.safe(self.refresh)),None))
        self.note=label('')
        self.note.setWordWrap(True)
        body.addLayout(row(self.filter,self.exec_filter,self.find,button('重置范围',self.clear_filters),
                    button('选门店与商品',self.safe(self.pick))))
        body.addLayout(row(button('同款其他店',partial(self.near,1)),button('本店其他商品',partial(self.near,0)),
                          button('同一常态',partial(self.near,2)),None,
                          button('勾选筛选结果',partial(self.mark,True)),button('取消当前勾选',partial(self.mark,False))))
        self.table=Table(self)
        self.count=label('')
        body.addWidget(self.count)
        body.addWidget(self.table,1)
        body.addWidget(PageBar(self.table))
        self.info=QTextBrowser()
        self.info.setMaximumHeight(115)
        body.addWidget(self.info)
        body.addWidget(self.note)
        self.next=button('预览改为一箱上限' if one_box else '配置勾选范围',self.safe(self.configure),True)
        self.migration=button('预览切换为箱规兼容',self.safe(lambda:self.launch(self.selected(),migrate=True)))
        self.migration.setVisible(not one_box)
        self.download=button('导出独立调整表',self.safe(self.export_table))
        self.read=button('回填调整表',self.safe(self.import_table))
        from strategy_lifecycle_ui import from_current
        self.delete_btn=button('删除 / 转移',self.safe(lambda:from_current(m,self)))
        self.delete_btn.setVisible(not one_box)
        body.addLayout(row(self.migration,self.download,self.read,self.delete_btn,button('草稿与回执',self.safe(self.records)),None,
                           button('返回',self.reject),self.next))
        for btn in (self.read,self.download):
            btn.setVisible(not one_box)
        self.table.selectionModel().currentChanged.connect(self.detail)
        self.table.rows.checkedChanged.connect(self.summarize)
        self.filter.currentIndexChanged.connect(self.refresh)
        self.exec_filter.currentIndexChanged.connect(self.refresh)
        self.find.textChanged.connect(self.refresh)
        if self.marked:self.exec_filter.setCurrentIndex(4)
        self.refresh()
        fit_dialog(self,1360,745)

    def safe(self,fn):
        return lambda *_:self.m.perform(fn)

    def mark(self,take):
        if take:self.marked.update(self.visible)
        else:self.marked.difference_update(self.visible)
        self.refresh()

    def summarize(self):
        hidden=len(self.marked.difference(self.visible))
        self.count.setText(f'显示 {len(self.visible):,} 组   本次勾选 {len(self.marked)-hidden:,} 组   筛选外 {hidden:,} 组不带入'
            +('   ·   '+self.focus[1] if self.focus else ''))

    def detail(self,*_):
        pair=self.table.current()
        if pair:
            issue=self.m.data.get(pair,self.extra.get(pair,{})).get('rule_issue')
            note='本批待核 · '+issue+'\n' if issue else ''
            self.info.setPlainText(note+about(self.active.get(pair),self.day))

    def near(self,axis):
        pair=self.table.current()
        if not pair:return
        g=self.active.get(pair,{}).get('managed')
        if axis==2 and not g:
            self.note.setText('本行没有常态归属')
            return
        self.clear_filters(refresh=False)
        if axis==2:self.filter.setCurrentIndex(self.filter.findData(g['gid']))
        else:
            self.focus=(axis,pair[axis])
            self.refresh()

    def clear_filters(self,*_,refresh=True):
        with QSignalBlocker(self.packing):self.packing.setCurrentIndex(0)
        for c in (self.price_floor,self.step_floor,self.value_floor):c.clear()
        self.focus=None
        with QSignalBlocker(self.find),QSignalBlocker(self.filter),QSignalBlocker(self.exec_filter):
            self.find.clear()
            self.filter.setCurrentIndex(0)
            self.exec_filter.setCurrentIndex(0)
        if refresh:self.refresh()

    def refresh(self,*_):
        cat=self.cat
        try:
            minimums=[pack.number(c.text().strip()) if c.text().strip() else None for c in (self.price_floor,self.step_floor,self.value_floor)]
        except ValueError:
            self.note.setText('请输入有效数值')
            self.visible=[]
            self.table.show_rows(('门店',),[],lambda _:(),self.marked)
            return
        q=self.find.text().strip().casefold()
        g=self.filter.currentIndex()
        ex=self.exec_filter.currentIndex()
        self.visible=[]
        for pair in sorted(self.keys):
            if self.focus and pair[self.focus[0]]!=self.focus[1]:continue
            s,k=pair
            r=self.active.get(pair)
            a=(r or {}).get('managed')
            d=self.m.data.get(pair,self.extra.get(pair,{}))
            step=d.get('pack_step')
            change=d.get('pack_change')
            if self.packing.currentIndex() and self.packing.currentText() not in (
                    '单件' if step==1 else '箱规品' if step and step>1 else '小数步长' if step else '',
                    change, '箱规变化' if change in ('换仓','同仓换包装','开放拆零') else ''):continue
            if any(v is not None and (d.get(k) is None or pack.number(d[k])<v)
                   for v,k in zip(minimums,('pack_price','pack_step','pack_value'))):continue
            if g==1 and (not r or a) or g==2 and r:continue
            if g>2 and (not a or a['gid']!=self.filter.currentData()):continue
            e=p.current(a,self.day) if a else None
            if ex==1 and not (a and a['own']) or ex==2 and not e:continue
            if ex==3 and not (a and any(v['end']>=self.day for v in a['events'])):continue
            if ex==4 and pair not in self.marked:continue
            if ex>4 and (not e or e['label']!=self.exec_filter.currentData()):continue
            if q and q not in ' '.join([s,k,title(self.m.stores,s),product(cat,k),owner_text(r),
                    (r or {}).get('product',''),(r or {}).get('id',''),(a or {}).get('gid',''),(e or {}).get('label','')]).casefold():continue
            self.visible.append(pair)
        def values(pair):
            s,k=pair
            r=self.active.get(pair)
            g=(r or {}).get('managed')
            event=p.current(g,self.day) if g else None
            independent=(g or {}).get('own',{})
            data=self.m.data.get(pair,self.extra.get(pair,{}))
            if g and (data.get('rule_issue') or not data):target='资料待核'
            elif g and data.get('state')=='核对中':target='核对中' if self.m.ready is False else '资料待核'
            else:target=text_range(data.get('new',(None,None)))
            return (title(self.m.stores,s),(r or {}).get('product',product(cat,k)),owner_text(r),
                    event['label'] if event else owner_text(r),target,
                    *(p.display(independent[t]) if t in independent else '跟随' if g else '—' for t in p.SIDES),
                    event['end'] if event else '—',k,s,(r or {}).get('reason',''),
                    *(data.get(t) for t in ('upper_mode','supply','pack_price','pack_step','pack_value','pack_change','previous_step','previous_value','pack_delta')))
        self.info.clear()
        self.table.show_rows(('门店','商品','常态归属','当前执行','有效下限 / 上限','独立下限','独立上限','临时截止','商品编码','门店编码','经营原因','上限方式','实际仓','基本售价','出库量','单箱货值','箱规变化','原步长','原单箱货值','单箱货值差'),
                             self.visible,values,self.marked)
        if self.visible:self.table.setCurrentIndex(self.table.rows.index(0,0))
        self.summarize()

    def pick(self):
        m=self.m
        stores=StorePicker(self,m.stores,plans=Repository(m.repo.path).list(),configured=m.configured_stores)
        if not stores.exec() or not stores.result_values:return
        picker=Picker(self,m.host,actual_prices=True)
        if not picker.exec() or not picker.result_values:return
        ss,ks=tuple(stores.result_values),tuple(picker.result_values)
        specs=picker.result_specs
        source=capture(m,self.day,ss)
        def fetch(progress,cancel):
            if specs:source.collect(cancel)
            from strategy_attainment import pack_info
            domain=read_scope(m.repo,ss,ks,specs,self.cat,source,self.day,cancel)[0]
            extra=set(domain.rows)-m.data.keys()
            if extra:
                from strategy_box import basis
                facts=basis(source,extra,self.cat,progress,cancel)
                self.extra.update({key:pack_info(f) for key,f in facts.items()})
            return domain
        domain=run(self,fetch,(),'核对实际供货仓')
        keys=set(domain.rows)
        self.note.setText(f'理论 {domain.theoretical} 组 · 命中 {len(keys)} · 排除 {domain.excluded} · 待核 {domain.unresolved}。原有勾选已换为本次名单。')
        self.theory=(domain.theoretical,len(keys),domain.excluded,domain.unresolved)
        self.keys.update(keys)
        self.marked=keys
        self.scope={pair:[wh,domain.revisions[wh]] for pair,wh in domain.warehouses.items()}
        self.clear_filters(refresh=False)
        self.exec_filter.setCurrentIndex(4)

    def selected(self):
        selected=[x for x in self.visible if x in self.marked]
        if not selected:raise ValueError('请勾选当前范围需要办理的店品')
        return selected

    def configure(self):
        self.launch(self.selected())

    def launch(self,keys,**kw):
        if self.m.host.readonly:raise ValueError('当前工作台只读，请在可编辑的工作台办理')
        if Proposal(self,keys,**kw).exec():self.accept()

    def export_table(self):
        pairs=self.selected()
        if not all(self.active.get(x,{}).get('managed') for x in pairs):raise ValueError('仅已加入常态的店品可做独立调整')
        path,_=QFileDialog.getSaveFileName(self,'导出独立调整表','本机店品独立调整.xlsx','Excel (*.xlsx)')
        if path:
            rows=sheets.template(pairs,self.active,self.ledger,self.m.stores)
            run(self,sheets.export,(path,sheets.HEADER,rows),'写入独立调整表')
            self.note.setText('留空保留原值。可填数量（含 0）、清除、恢复跟随。单位填件或箱。')

    def import_table(self):
        path,_=QFileDialog.getOpenFileName(self,'回填调整表','','Excel (*.xlsx)')
        if path:
            changes,source,data=run(self,sheets.read,(path,),'核对原表行')
            self.launch(list(changes),changes=changes,source=source,raw=data)

    def records(self):
        log=History(self)
        if log.exec():self.launch(**log.parameters)



def panel(layout):
    widget=QWidget()
    layout.setContentsMargins(1,1,1,1)
    widget.setLayout(layout)
    return widget


class History(QDialog):
    def __init__(self,hub):
        super().__init__(hub)
        self.hub=hub
        self.setWindowTitle('归属草稿与回执')
        body=QVBoxLayout(self)
        self.table=Table(self)
        self.items={v[0]:v[1:] for v in p.history(hub.m.repo,hub.tenant)}
        self.checked=set()
        self.table.show_rows(('时间','办理内容','状态','确认编号'),self.items,
            lambda k:(*self.items[k][:2],'已保存' if self.items[k][2] else '预览留稿',k),self.checked)
        body.addWidget(self.table)
        body.addWidget(PageBar(self.table))
        def mark():
            self.checked.update(k for k,v in self.items.items() if not v[2])
            self.table.viewport().update()
        def drop():
            from strategy_lifecycle_ui import cleanup
            result=cleanup(self,hub.m,'plan',{k:self.items[k][0] for k in self.checked})
            if result:
                done,held=result
                hub.note.setText(f'已删除 {len(done)} 份预览草稿，保护 {len(held)} 份关联原件。')
                self.reject()
        self.drop=button('删除勾选草稿',hub.safe(drop))
        body.addLayout(row(button('勾选全部未提交',mark),self.drop,None,button('返回',self.reject),button('打开记录',hub.safe(self.read),True)))
        fit_dialog(self,870,520)

    def read(self):
        key=self.table.current()
        if not key:raise ValueError('请选择原草稿或回执')
        args,raw,receipt=p.history(self.hub.m.repo,self.hub.tenant,key)
        if receipt:
            d=QDialog(self)
            d.setWindowTitle('已保存范围与未办理项 · '+receipt['actor'])
            body=QVBoxLayout(d)
            table=Table(d)
            data=[(s,k,op,before,after) for s,k,before,after,op in receipt['changed']]
            data.extend((s,k,why,[],'未提交') for s,k,why in receipt['omitted'])
            table.show_rows(('门店','商品','处理','原记录','新记录'),range(len(data)),
                lambda i:(*data[i][:3],'、'.join(data[i][3]),data[i][4] or '回到日常模型'))
            body.addWidget(label(receipt['action']['reason']))
            body.addWidget(table)
            body.addWidget(PageBar(table))
            body.addWidget(button('返回',d.reject))
            fit_dialog(d,980,600)
            d.exec()
            return
        if args['day']!=self.hub.day:raise ValueError('此预览已跨业务日，请按当前有效成员重新选择')
        changes={(s,k):dict(local,old_proof=proof,scope=scope) for s,k,local,scope,proof in args['rows']}
        self.parameters=dict(keys=list(changes),changes=changes,source=args['args'].get('source'),raw=raw,
                             draft=dict(args['args'],resumed_from=key),actor=args['actor'])
        self.accept()


DIFF=('门店','商品','办理方式','原归属','原下限 / 上限','拟执行下限 / 上限','核对结果','实际仓','出库量','位置',
      '保障补量','最多可补','单箱货值','原上限货值','新上限货值','上限货值差','常态含独立','下限来源','上限来源',
      '商品编码','门店编码','原表行','仓档版本','原记录','经营原因','原上限方式','新上限方式','可用','有效在途','保障后持有','本次新增超量','新增超量货值','原保障量','保障量变化','保障货值差')


class Proposal(QDialog):
    def __init__(self,hub,keys,*,changes=None,source=None,raw=None,draft=None,actor='',migrate=False):
        super().__init__(hub)
        self.setWindowTitle('配置与确认 · 仅办理当前名单')
        self.setObjectName('planProposal')
        self.hub=hub
        self.migrate=migrate or (draft or {}).get('migrate',False)
        self.keys=keys
        self.m=hub.m
        self.changes=changes or {}
        self.source=source
        self.raw=raw
        self.one=hub.one_box if not draft else draft.get('one_box',False)
        self.frozen=draft
        self.review=None
        self.op=choice(p.OPS)
        self.event=choice(['选择待结束安排'])
        events={x['id']:x for pair in keys for x in hub.active.get(pair,{}).get('managed',{}).get('events',[])
                       if x['end']>=hub.day}
        for key,e in events.items():
            self.event.addItem(e['label']+' · '+e['start']+' 至 '+e['end']+' · '+key[:8],key)
        self.replace=QCheckBox('允许本期替代独立值')
        self.start,self.end=QDateEdit(),QDateEdit()
        for ctl,field in ((self.start,'start'),(self.end,'end')):
            ctl.setCalendarPopup(True)
            ctl.setDisplayFormat('yyyy-MM-dd')
            ctl.setMinimumDate(QDate.fromString(hub.day,'yyyy-MM-dd'))
            ctl.setDate(QDate.fromString((draft or {}).get(field,hub.day),'yyyy-MM-dd'))
        self.date_line=panel(row(label('临时开始'),self.start,label('结束（含）'),self.end,self.replace))
        self.start.dateChanged.connect(self.end.setMinimumDate)
        self.name=edit('新策略名称')
        self.dest=choice(['选择目标常态'])
        for name,k in named(hub.groups):self.dest.addItem(name,k)
        self.execution=choice(['新增兼容，修改保留',pack.FLEX,pack.STRICT])
        self.side_actions=[choice(['保留原值','设置数量','取消限制']) for _ in p.SIDES]
        self.mode=choice(['自定义','严格件数','售罄再补','提前补一箱','保持一至两箱','停止新增'])
        self.lo=edit('空白保留，或填清除')
        self.hi=edit('空白保留，或填清除')
        self.lu=choice(['件','箱'])
        self.hu=choice(['件','箱'])
        for control,action in zip((self.lo,self.hi),self.side_actions):
            control.textChanged.connect(lambda text,a=action:a.setCurrentIndex(2 if text=='清除' else int(bool(text.strip()))))
        self.keep=choice(['保留独立值','取消原独立值'])
        self.adopt=QCheckBox('确认转移或接管')
        self.legacy=QCheckBox('已核对旧重叠记录')
        self.release=QCheckBox('明确解除原停补')
        self.follow=[QCheckBox('下限恢复跟随'),QCheckBox('上限恢复跟随')]
        self.fixed=QCheckBox('按当前箱规只改一次，固定件数')
        self.why=edit('填写本次经营原因')
        self.who=edit('填写经办人')
        self.who.setText(actor)
        self.hint=label('')
        self.hint.setWordWrap(True)
        body=QVBoxLayout(self)
        self.lo_title=label('下限')
        self.hi_title=label('上限')
        intent=QVBoxLayout()
        intent.addLayout(row(self.op,self.dest,self.name,self.mode,self.execution,self.keep,self.event))
        intent.addWidget(self.date_line)
        intent.addLayout(row(self.lo_title,self.side_actions[0],self.lo,self.lu,self.hi_title,self.side_actions[1],self.hi,self.hu,*self.follow,self.fixed))
        intent.addLayout(row(self.adopt,self.legacy,self.release,self.why,self.who))
        self.intent=panel(intent)
        body.addWidget(self.intent)
        body.addWidget(self.hint)
        self.summary=label('')
        self.summary.setWordWrap(True)
        body.addWidget(self.summary)
        self.table=Table(self)
        self.view=choice(['全部','本次变更','待核或排除','无变化','有独立调整','上限不足一箱','解除停补','箱规变化'])
        self.search=edit('搜索门店、商品、处理原因')
        self.filter_bar=panel(row(self.view,self.search,button('导出差异',hub.safe(self.export_diff))))
        body.addWidget(self.filter_bar)
        body.addWidget(self.table,1)
        body.addWidget(PageBar(self.table))
        self.details=QTextBrowser()
        self.details.setMaximumHeight(102)
        body.addWidget(self.details)
        self.fix_low,self.fix_high=edit('例外下限'),edit('例外上限')
        self.fix_lu,self.fix_hu=choice(['件','箱']),choice(['件','箱'])
        self.apply_to=choice(['当前行','当前门店','当前商品'])
        self.exceptions=panel(row(self.apply_to,self.fix_low,self.fix_lu,self.fix_high,self.fix_hu,
            button('确认替代并重核',hub.safe(partial(self.correct,False))),
            button('排除该组',hub.safe(partial(self.correct,True)))))
        body.addWidget(self.exceptions)
        self.check=button('预览变化',hub.safe(self.build),True)
        self.back=button('返回修改',self.reset)
        self.confirm=button('确认已核范围',hub.safe(self.commit),True)
        self.partial=QCheckBox('仅保存已核项，待核项保留原安排')
        body.addLayout(row(button('返回',self.reject),self.back,self.partial,None,self.check,self.confirm))
        self.op.currentIndexChanged.connect(self.change_action)
        if draft:
            self.op.setCurrentText(draft['op'])
            self.event.setCurrentIndex(max(0,self.event.findData(draft.get('event_id'))))
            self.replace.setChecked(bool(draft.get('replace_own')))
            self.release.setChecked(bool(draft.get('release')))
            self.adopt.setChecked(bool(draft.get('adopt')))
            self.legacy.setChecked(bool(draft.get('overlap')))
        self.mode.currentIndexChanged.connect(self.adapt)
        self.view.currentIndexChanged.connect(self.render)
        self.search.textChanged.connect(self.render)
        self.partial.toggled.connect(self.ready)
        self.table.selectionModel().currentChanged.connect(self.detail)
        if self.one:
            self.name.setText('上限随实际箱规')
            self.hi.setText('1')
            self.hu.setCurrentIndex(1)
        if draft and draft.get('upper_mode'):self.execution.setCurrentText(draft['upper_mode'])
        if source or self.migrate:self.op.setCurrentText(p.EDIT)
        if self.migrate:
            self.why.setText((draft or {}).get('reason','切换为箱规兼容'))
            self.adopt.setText('确认接管所选原上限')
        if draft:
            self.name.setText(draft.get('label',''))
            self.why.setText(draft['reason'])
            self.fixed.setChecked(draft.get('fixed',False))
            self.keep.setCurrentIndex(0 if draft.get('keep') else 1)
            for side,follow,box,unit in zip(p.SIDES,self.follow,(self.lo,self.hi),(self.lu,self.hu)):
                follow.setChecked(side in draft.get('reset',[]))
                if side in draft.get('terms',{}):
                    value=draft['terms'][side]
                    box.setText(str(value[0]) if value else '清除')
                    if value and value[1]==p.OFFSET:
                        self.mode.setCurrentText('提前补一箱')
                        self.lo.setText(str(value[2]))
                    elif value:unit.setCurrentText(value[1])
            self.dest.setCurrentIndex(max(0,self.dest.findData(draft.get('gid'))))
        self.reset()
        fit_dialog(self,1420,805)

    def change_action(self,*_):
        if not self.source and not self.frozen:self.changes.clear()
        for c in (*self.follow,self.replace,self.release,self.adopt,self.legacy):c.setChecked(False)
        self.adapt()

    def correct(self,skip):
        pair=self.table.current()
        if not pair:return
        if skip and self.op.currentText()==p.REVISE:raise ValueError('统一修订不能排除部分成员，请核对独立值')
        subset=self.apply_to.currentIndex()
        delta={} if skip else p.preset('自定义',self.fix_low.text().strip(),self.fix_high.text().strip(),
                           self.fix_lu.currentText(),self.fix_hu.currentText())
        if not skip and not delta and self.op.currentText()!=p.SEASON:raise ValueError('请至少填写一个独立字段')
        for key in self.table.rows.identities:
            if (not subset and pair!=key) or (subset and pair[subset-1]!=key[subset-1]):continue
            changes=dict(self.changes.get(key,{}),skip=skip)
            if not skip:
                if self.op.currentText() in (p.SEASON,p.EDIT):
                    changes.update(terms={**self.review['rows'][key]['requested'],**delta},replace_own=True)
                else:changes['specific']={**changes.get('specific',{}),**delta}
            self.changes[key]=changes
        self.confirm.setEnabled(False)
        self.reset()
        self.build()

    def adapt(self,*_):
        op=self.op.currentText()
        importing=bool(self.source or self.migrate)
        edit=op in (p.NEW,p.EDIT,p.REVISE,p.SEASON) and not importing and not self.one
        moving=op in (p.NEW,p.JOIN)
        setting=self.mode.currentText()
        direct=edit and setting in ('自定义','严格件数')
        early=edit and setting=='提前补一箱'
        self.op.setEnabled(not self.one and not importing)
        self.dest.setVisible(op in (p.JOIN,p.REVISE))
        self.name.setVisible(op in (p.NEW,p.REVISE,p.SEASON))
        self.event.setVisible(op==p.END)
        self.date_line.setVisible(op==p.SEASON)
        self.name.setPlaceholderText('临时名称' if op==p.SEASON else '新策略名称')
        self.mode.setVisible(edit)
        self.keep.setVisible(moving and not self.one)
        self.fixed.setVisible(self.one)
        self.execution.setVisible(direct and setting!='严格件数')
        for action in self.side_actions:action.setVisible(direct)
        self.adopt.setVisible(moving or self.migrate)
        self.legacy.setVisible(moving)
        for c in self.follow:c.setVisible(op in (p.FOLLOW,p.REVISE))
        for c in (self.hi,self.hi_title):c.setVisible(direct)
        for c in (self.lo,self.lo_title):c.setVisible(direct or early)
        self.lo_title.setText('库存剩余多少开始补' if early else '下限')
        for c in (self.lu,self.hu):c.setVisible(direct and setting=='自定义')
        self.hint.setText({p.JOIN:'已有归属将转入所选常态，原历史保留。请核对独立值的处理方式。',
            p.REVISE:'统一修订核对完整成员，未选恢复的独立字段保留。可同时变更常态名称。',
            p.FOLLOW:'取消所选字段的独立值，采用当前有效常态。',
            p.SEASON:'仅替代填写的字段。截止日当天有效，次日按届时常态及独立值恢复。出现交叉须先拆期或排除。',
            p.END:'仅结束所选临时安排，今天起重新按常态及独立值执行。已冻结作业不变。',
            p.REMOVE:'结束归属后按日常模型计算。若要停止新增补货，请设置上限 0。'}.get(op,
            '按实际供货仓换算。兼容允许必要的首箱或保障整箱。售罄再补预设为下限 1 件、上限 1 箱。上限 0 停止新增。'))
        if self.migrate:self.hint.setText('保留件数目标，仅将所选严格上限改为箱规兼容。旧规则转常态，已有常态使用独立上限。停补及冲突项不切换。')
        elif importing:self.hint.setText('已读取本机独立调整清单 · '+self.source['name'])
        if self.one:self.hint.setText('只改正上限不足一箱的勾选店品，保留下限。旧策略须明确接管，已归属项改为独立上限。')
        if self.frozen:self.hint.setText('恢复原预览，须重新核对。当时的仓档、库存或策略发生变化将单列。')

    def reset(self):
        if self.sender() is self.back and not self.source and not self.frozen:self.changes.clear()
        self.review=None
        self.intent.setEnabled(not self.frozen)
        self.exceptions.hide()
        self.filter_bar.hide()
        self.partial.hide()
        self.back.hide()
        self.confirm.hide()
        self.check.show()
        self.adapt()
        self.summary.setText(f'拟核对 {len(self.keys):,} 组。生效日期 {self.hub.day}。未预览，未保存。')
        self.table.show_rows(('门店','商品','原归属','原下限 / 上限','商品编码','门店编码','原上限方式'),self.keys,
            lambda pair:(title(self.m.stores,pair[0]),product(self.hub.cat,pair[1]),owner_text(self.hub.active.get(pair)),
                         text_range(self.m.data.get(pair,self.hub.extra.get(pair,{})).get('new',(None,None))),pair[1],pair[0],self.m.data.get(pair,{}).get('upper_mode','—')))
        self.details.clear()
        if self.keys:self.table.setCurrentIndex(self.table.rows.index(0,0))

    def options(self):
        if self.frozen:return dict(self.frozen)
        op=self.op.currentText()
        reset=[t for t,c in zip(p.SIDES,self.follow) if c.isChecked()] if op in (p.FOLLOW,p.REVISE) else []
        if op==p.FOLLOW and not reset:raise ValueError('请选择恢复跟随的字段')
        patch={}
        if op in (p.NEW,p.EDIT,p.REVISE,p.SEASON) and not self.source and not self.migrate:
            patch=p.preset(self.mode.currentText(),self.lo.text().strip(),self.hi.text().strip(),
                           self.lu.currentText(),self.hu.currentText())
        if self.mode.currentText() in ('自定义','严格件数') and op in (p.NEW,p.REVISE,p.SEASON,p.EDIT) and not self.source:
            for side,action in zip(p.SIDES,self.side_actions):
                if action.currentIndex()==0:patch.pop(side,None)
                if action.currentIndex()==2:patch[side]=None
                if action.currentIndex()==1 and not patch.get(side):raise ValueError('请选择设置数量并填写有效目标')
        args=dict(op=op,label=self.name.text().strip() if op in (p.NEW,p.REVISE,p.SEASON) else '',reason=self.why.text().strip(),terms=patch,reset=reset,
                  adopt=self.adopt.isChecked(),release=self.release.isChecked(),overlap=self.legacy.isChecked(),
                  keep=self.keep.currentIndex()==0,one_box=self.one,fixed=self.fixed.isChecked(),source=self.source)
        if self.migrate:
            args.update(migrate=True,upper_mode=pack.FLEX)
        elif p.HIGH in patch:
            if self.mode.currentText()=='严格件数' or patch[p.HIGH] and patch[p.HIGH][1]!=p.FIXED:
                args['upper_mode']=pack.STRICT
            elif self.execution.currentIndex():args['upper_mode']=self.execution.currentText()
        if op==p.SEASON:args.update(start=self.start.text(),end=self.end.text(),replace_own=self.replace.isChecked())
        if op==p.END:
            if not self.event.currentData():raise ValueError('请选择需要结束的临时安排')
            args['event_id']=self.event.currentData()
        if op in (p.REVISE,p.JOIN):args['gid']=self.dest.currentData()
        return args


    def execute(self,writing=False):
        from strategy_analysis import roster_proof
        from store_history import strategy_issue
        from product_strategy_ui import roster
        from contextlib import ExitStack
        from catalog_write_lock import acquire
        from app_defaults import WAREHOUSES
        m,h=self.m,self.hub
        if m.host.readonly:raise ValueError('当前工作台只读')
        actor=self.who.text().strip()
        if not actor:raise ValueError('请填写实际经办人')
        refreshed=m.manager.data
        if (m.day!=today() or not refreshed or h.cat.signatures!=refreshed.signatures or
            refreshed.validation(k for s,k in self.keys)!=h.cat.validation(k for s,k in self.keys)):raise Conflict('日期或仓资料已变，请返回工作台刷新')
        shops={s for s,k in self.keys}
        source=capture(m,h.day,shops)
        opts=self.options()
        opts['merchant']=h.tenant
        def process(progress,cancel):
            if local_identity(m.repo.path)[0]!=h.tenant:raise Conflict('企业已切换，请重新进入')
            if roster_proof(roster(m.repo.path),shops)!=roster_proof(m.stores,shops):
                raise Conflict('门店档案已变化，请重新打开')
            facts=basis(source,self.keys,h.cat,progress,cancel)
            for pair in self.keys:
                f=facts.setdefault(pair,{})
                entered=self.changes.get(pair,{})
                test=entered.get('scope') or h.scope.get(pair)
                if test and [f.get('wh'),f.get('version')]!=test:f['issue']='筛选后供货仓或版本已变化，请重新选品'
                if entered.get('old_proof') and p.stamp(p.proof(f))!=entered['old_proof']:f['issue']='预览依据已变化，请重新配置'
                if pair[0] not in m.stores:f['issue']='门店缺档'
                elif opts['op'] != p.REMOVE and (issue:=strategy_issue(m.stores[pair[0]])):
                    f['issue']=issue
            if writing:
                from store_history import write_scope
                with write_scope(m.repo.path,cancel), ExitStack() as stack:
                    if roster_proof(roster(m.repo.path),shops)!=roster_proof(m.stores,shops):
                        raise Conflict('门店档案已变化，请重新打开')
                    cache=m.manager.cache
                    for wh in WAREHOUSES:stack.enter_context(acquire(cache.repository.folder,wh,cancel))
                    if cache.signatures()!=h.cat.signatures:raise Conflict('仓资料已更新，请重新核对')
                    return p.save(m.repo,self.review,facts,actor,progress,cancel)
            data=h.cat.validation(k for s,k in self.keys)
            result=p.preview(h.ledger,self.keys,opts,facts,h.day,data,changes=self.changes,cancel=cancel)
            result['original']=self.raw
            p.retain(m.repo,result,h.tenant,self.changes,actor,h.scope,progress,cancel)
            return result
        return run(self,process,(),'核对原依据并保存' if writing else '计算实际仓上限及差异')

    def build(self):
        self.review=self.execute()
        self.intent.setEnabled(False)
        self.check.hide()
        self.back.show()
        self.confirm.show()
        self.filter_bar.show()
        self.exceptions.setVisible(self.op.currentText() in (p.SEASON,p.EDIT,p.NEW,p.JOIN,p.REVISE)
                                  and not (self.frozen or self.source or self.one or self.migrate))
        self.take=p.pending(self.review)
        rows=self.review['rows']
        self.omit=sum(bool(r['problem']) for r in rows.values())
        self.blocked=bool(self.omit and self.op.currentText()==p.REVISE)
        self.partial.setChecked(False)
        self.partial.setVisible(bool(self.omit and not self.blocked))
        with QSignalBlocker(self.view),QSignalBlocker(self.search):
            self.view.setCurrentIndex(0)
            self.search.clear()
        self.hint.setText('已留稿 '+self.review['uid'][:8]+' · 发布范围按配置前勾选，预览筛选仅用于查看。逐店或逐款修正只改预览可见范围。')
        self.render()

    def commit(self):
        if not self.confirm.isEnabled():return
        self.confirm.setEnabled(False)
        try:
            self.receipt=self.execute(True)
        finally:
            self.ready()
        self.m.count.update_text(f"已保存 {len(self.receipt['changed'])} 组 · 回执 {self.receipt['id'][:8]}")
        self.accept()

    def ready(self,*_):
        if self.review:
            self.confirm.setEnabled(bool(self.take) and not self.blocked and (not self.omit or self.partial.isChecked()))
            self.confirm.setText(f'本次保存 {len({s for s,k in self.take})} 店 {len({k for s,k in self.take})} 款 {len(self.take):,} 组')

    def values(self,pair):
        s,k=pair
        r=self.review['rows'][pair]
        t=r.get('trial',{})
        origins=r.get('execution',{}).get('origins',{})
        f=r['proof']
        after=t.get('guarantee',0) if t else None
        before=r.get('prior_trial',{}).get('guarantee',0) if r.get('prior_trial') else None
        pos=f.get('position')
        price=f.get('price')
        projected=pos+after if after is not None and pos is not None else None
        extra=pack.excess(pos,r['new'][1],after) if projected is not None else None
        delta=after-before if after is not None and before is not None else None
        return (title(self.m.stores,s),r['product'],r['op'],r['was'],r.get('old_issue') or text_range(r['old']),
                text_range(r['new']) if 'new' in r else '暂不办理',r['problem'] or '已核',
                f['wh'],f['step'],f['position'],t.get('guarantee'),t.get('legal'),r.get('pack_value'),
                r.get('prior_value'),r.get('estimate'),r.get('delta'),text_range(r['normal']) if r.get('normal') else '—',
                origins.get(p.LOW),origins.get(p.HIGH),k,s,r['line'],f['version'],'、'.join(r['source']),r.get('reason',''),
                r.get('old_mode'),r.get('execution',{}).get('upper_mode'),f.get('available'),f.get('transit'),
                projected,extra,extra*price if price and extra is not None else None,before,delta,
                delta*price if price and delta is not None else None)

    def render(self,*_):
        if not self.review:return
        q=self.search.text().strip().casefold()
        mode=self.view.currentIndex()
        rows=self.review['rows']
        visible=[]
        for pair,r in rows.items():
            step=r['proof']['step']
            high=r.get('new',(None,None))[1]
            if mode==1 and pair not in self.take or mode==2 and not r['problem'] or mode==3 and r['op']!='无变化':continue
            if mode==4 and not (r.get('plan') or {}).get('own'):continue
            if mode==5 and not (step and high and high<step) or mode==6 and not r.get('relax'):continue
            if mode==7 and self.hub.active.get(pair,{}).get('pack_step',step)==step:continue
            if q and q not in ' '.join([*pair,r['product'],r['problem'],title(self.m.stores,pair[0])]).casefold():continue
            visible.append(pair)
        known=[r['delta'] for r in self.take.values() if r['delta'] is not None]
        self.summary.setText(f"保障试算，不含完整模型 · {len({s for s,k in rows})} 店 {len({k for s,k in rows})} 款 · "+f'显示 {len(visible):,} / {len(rows):,} 组 · 拟变更 {len(self.take):,} · 待核或排除 {self.omit:,} · 无变化 {len(rows)-len(self.take)-self.omit:,}'
                f' · 上限货值差 {amount(sum(known) if known else None)}（可比 {len(known)}/{len(self.take)}，不代表签发额）'
                +(' · 统一修订有待核项，请修正或单独调整' if self.blocked else ''))
        self.details.clear()
        self.table.show_rows(DIFF,visible,self.values)
        if visible:self.table.setCurrentIndex(self.table.rows.index(0,0))
        self.ready()

    def detail(self,*_):
        pair=self.table.current()
        if not pair:return
        lines=[about(self.hub.active.get(pair),self.hub.day)]
        if self.review:
            r=self.review['rows'][pair]
            if r['problem']:lines.insert(0,r['problem'])
            elif r.get('plan'):
                lines.insert(0,f"拟执行 {r['execution']['executing']}   常态与独立 {text_range(r['normal'])}   "+
                    '   '.join(x['label']+' '+x['start']+' 至 '+x['end'] for x in r['plan']['events']))
            else:lines.insert(0,'移出后回到日常模型')
            if r.get('old_issue'):lines.insert(0,r['old_issue'])
            for v in r.get('periods',[]):
                if v['start']>self.hub.day:lines.insert(0,'期间目标 '+text_range(v['values']))
                lines.insert(0,f"{v['label']} {v['start']} 至 {v['end']} · {v['restore']} 预计 {text_range(v['following'])}")
        self.fix_low.clear()
        self.fix_high.clear()
        self.details.setPlainText('\n'.join(lines))

    def export_diff(self):
        path,_=QFileDialog.getSaveFileName(self,'导出本次完整差异','店品归属与差异.xlsx','Excel (*.xlsx)')
        if path:run(self,sheets.export,(path,DIFF,(self.values(pair) for pair in self.keys)),'写入差异')


def show_frozen(parent,entry):
    s,r=entry
    audit=r.get('_product_limit') or {}
    guard=r.get('_product_holding') or {}
    members=audit.get('policies') or guard.get('policies') or ()
    d=QDialog(parent)
    d.setWindowTitle('本批冻结依据 · '+str(s)+' / '+str(r.get('E','')))
    layout=QVBoxLayout(d)
    detail=QTextBrowser()
    title=(r.get('_strategy_origin') or {}).get('text') or (p.LEGACY if members else p.DEFAULT)
    lines=[title,'本批候选量 '+fmt(audit.get('candidate_before'))+' → '+fmt(audit.get('candidate'))+
           '    可用 '+fmt(r.get('K'))+'    有效在途 '+fmt(r.get('L')),
           audit.get('problem') or audit.get('reason') or guard.get('reason') or '未留存本批限制说明']
    for member in members:
        if not isinstance(member,dict):continue
        lines.append(f"\n{member.get('name','')} · {member.get('id','')} V{member.get('revision','—')}")
        lines.append('原因 '+member.get('reason',''))
        if member.get('managed'):
            g=member['managed']
            lines.extend([f"常态 {g['label']} V{g['version']}  {g['gid']}",f"加入 {g['joined']}  {g['join_reason']}"])
            if member.get('temporary'):lines.append('替代期间 '+' 至 '.join(member['temporary']))
            lines.extend(f"{wh} · {version} · 本批出库 {step}" for wh,version,step in member.get('route_evidence',()))
    detail.setPlainText('\n'.join(lines))
    layout.addWidget(detail)
    layout.addWidget(button('返回当前审核',d.reject))
    fit_dialog(d,740,480)
    d.exec()
