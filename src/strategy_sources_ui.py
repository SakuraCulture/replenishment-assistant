"""Scope-aware sources, isolated supplement and historical comparison in the strategy editor."""
from collections import Counter, defaultdict
from decimal import Decimal
from functools import partial

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QDialog, QVBoxLayout, QTabWidget, QMessageBox, QComboBox, QLabel
from business_ui import run
from configuration_ui import fit_dialog
from daily_desk import row, Brief
from runtime_support import Cancelled, checkpoint
from strategy_sources import TITLES, capture_editor, group, counts, descriptor, choose
from strategy_fetch import ACTIONS, BLOCK, LOCAL, NEW, plan, scopes, perform
from strategy_trial_store import folder, signature, read
from strategy_stock import evidence, money
from strategy_tables import Table, PageBar, title, product, fmt, amount, summary, breakdown, analysis_table
from strategy_analysis import analyze, terms
from ui_controls import button


def brief(r):
    c=counts(r)
    return ' · '.join(k+' '+str(c.get(k,0))+' 店' for k in TITLES)


def history(sources,r,day,progress,cancel):
    from strategy_archives import find
    lookup=find(sources.path,sources.day,set(r['pairs']),cancel,before=True)
    data=[]
    groups=defaultdict(lambda:dict(stores=set(),pairs=0,known=0,priced=0,total=Decimal(0)))
    for s,records in lookup.items():
        checkpoint(cancel)
        options=[v for v in records if not day or v['day']==day]
        if not options:
            continue
        d=max(v['day'] for v in options)
        group=groups[d]
        group['stores'].add(s)
        same=[v for v in options if v['day']==d]
        priority=[v for v in same if v['kind']=='daily'] or same
        group['pairs']+=len(r['pairs'][s])
        try:
            if len({v['sha'] for v in priority})!=1:
                raise ValueError('同日有多份不同依据，未合计')
            v=priority[0]
            progress('核实历史 · '+s+' · '+d)
            result=v['ref'].read()
            facts=evidence(result,s,r['pairs'][s],sources.catalog,d,cancel)
            for k,pair in r['pairs'][s].items():
                item=analyze(terms(pair),facts.get(k,{}))
                net=item.get('cover_value')
                group['known']+=int(item.get('position') is not None)
                if net is not None:
                    group['priced']+=1
                    group['total']+=net
                data.append((d,s,k,item.get('position'),item.get('step'),item.get('cover'),
                    item.get('sale'),net,v['number'],item.get('pending') or item.get('risk')))
        except Cancelled:
            raise
        except Exception as error:
            data.append((d,s,'待核',None,None,None,None,None,'',str(error)[:125]))
    return groups,data


class SourcesDialog(QDialog):
    def __init__(self,editor,report):
        super().__init__(editor)
        self.setObjectName('strategyTrialSources')
        self.setWindowTitle('资料与进度 · 本次策略测算')
        self.editor,self.r=editor,report
        self.owner=editor.owner
        self.path=self.owner.repo.path
        self.home=folder(self.owner.repo)
        self.stores=self.owner.stores
        self.uid,self.day=editor.j.uid,editor.j.day
        self.subset=report is editor.subset_trial
        self.changed=False
        self.filter=''
        layout=QVBoxLayout(self)
        self.intro=Brief()
        layout.addWidget(self.intro)
        self.feedback=Brief()
        layout.addWidget(self.feedback)
        self.counters=[button('全部',partial(self.render,''))]
        for name in TITLES:
            control=button(name,partial(self.render,name))
            self.counters.append(control)
        layout.addLayout(row(*self.counters))
        self.tabs=QTabWidget()
        self.table=Table(self)
        self.table.setObjectName('strategyEvidenceByStore')
        self.tabs.addTab(self.table,'门店依据')
        self.detail=[]
        for name in ('按门店','按商品','店品明细'):
            table=Table(self)
            self.tabs.addTab(table,name)
            self.detail.append(table)
        layout.addWidget(self.tabs,1)
        self.pages=PageBar(self.tabs)
        layout.addWidget(self.pages)
        self.notice=Brief()
        layout.addWidget(self.notice)
        self.supplement=[button(name,partial(self.preview,i)) for i,name in enumerate(ACTIONS)]
        layout.addLayout(row(*self.supplement))
        self.pick=button('选择本店依据',self.choose_one)
        self.update_one=button('更新本店资料',lambda:self.preview(3))
        self.historical=button('查看历史参考',self.open_history)
        layout.addLayout(row(self.pick,self.update_one,self.historical,None,button('返回配置',self.accept)))
        self.pulse=QTimer(self)
        self.pulse.setInterval(400)
        self.pulse.timeout.connect(self.tick)
        self.show_review()
        if editor.trial_active:
            self.pulse.start()
        fit_dialog(self,1240,700)

    def show_review(self):
        r=self.r
        self.intro.update_text(('仅勾选' if self.subset else '全部待改')+f" {len(r['keys']):,} 行 · "+summary(r))
        self.feedback.update_text(self.editor.fin.original if self.editor.trial_active else
                   breakdown(r) or '完整资料表示具备试算依据。已完成门店另列。历史参考不合计到今日。')
        names=counts(r)
        self.counters[0].setText('全部 '+str(len(r['pairs']))+' 店')
        for ctl,key in zip(self.counters[1:],TITLES):
            ctl.setText(key+' '+str(names.get(key,0))+' 店')
        self.batches=scopes(r)
        for btn,name,batch in zip(self.supplement,ACTIONS,self.batches):
            btn.setText(f'{name} {len(batch)} 店')
            btn.setEnabled(bool(batch) and not self.editor.trial_active and not self.owner.host.readonly)
        self.pick.setEnabled(not self.editor.trial_active)
        self.update_one.setEnabled(not self.editor.trial_active and not self.owner.host.readonly)
        self.historical.setEnabled(not self.editor.trial_active)
        self.last=read(self.home,'fetch',signature(self.uid)) or {}
        if self.last.get('day')!=self.day:
            self.last={}
        self.render(self.filter)
        for i,table in enumerate(self.detail):
            analysis_table(table,r,i,self.stores,self.editor.catalog)

    def present(self,s):
        r=self.r
        c=r['coverage'].get(s,{})
        item=r.get('audit',{}).get(s,{})
        origin=c.get('origin') or {}
        mode={'double':'原拟各算一次','proposal':'复用原基准','revalue':'重估金额',
              'reused':'复用已核结果'}.get(item.get('mode'),'')
        state='已完成' if s in r['complete'] else r['model_errors'].get(s) or (
            '先修正本店配置' if s in r['blocked'] else c.get('reason') or '可精算')
        if self.editor.trial_active:
            live=self.editor.trial.stats
            state={'queued':'等待派发','running':'正在测算','computed':'新算完成','reused':'复用完成'
                }.get(live.get('states',{}).get(s),live.get('reasons',{}).get(s,state))
        last=self.last.get('items',{}).get(s,{})
        refs=c.get('history') or []
        return (title(self.stores,s),s,group(c),state,c.get('source'),c.get('date') or
            (refs[0]['day']+' 仅参考' if refs else ''),c.get('known'),c.get('missing'),len(r['pairs'][s]),
            mode,item.get('rows'),origin.get('number'),origin.get('sha'),last.get('state'),last.get('message'),
            last.get('command'),last.get('task'))

    def render(self,key):
        self.filter=key
        present=[s for s in self.r['pairs'] if not key or group(self.r['coverage'].get(s,{}))==key]
        self.table.show_rows(('门店','门店编码','资料范围','精算状态与下一步','来源','依据日期','库存已核',
             '库存待核','涉及组数','计算依据','整店行数','作业编号','原件或快照摘要','上次补取','补取说明',
             '原采集编号','导出任务号'),present,self.present,widths=(185,125,125,290,146,158,96,96,96,155,96,226,254,115,246,256,245))
        self.tabs.setCurrentIndex(0)
        self.notice.update_text((key or '本次范围')+f' {len(present)} 店 · 下方补取按各自按钮范围预览，勾选后才办理。')
        for btn,name in zip(self.counters,['',*TITLES]):
            btn.setCheckable(True)
            btn.setChecked(key==name)

    def tick(self):
        if self.editor.trial_active:
            self.feedback.update_text(self.editor.fin.original)
            model=self.table.rows
            model.cache.clear()
            if model.rowCount():
                model.dataChanged.emit(model.index(0,3),model.index(model.rowCount()-1,3))
        else:
            self.pulse.stop()
            self.r=(self.editor.subset_trial if self.subset else self.editor.review) or self.r
            self.show_review()

    def selected(self):
        store=self.table.current()
        if not store or self.tabs.currentIndex():
            self.notice.update_text('请先在「门店依据」点击一家门店')
            return None
        return store

    def apply_choice(self,updates):
        if not updates or self.editor.j.uid!=self.uid or self.r['key']!=(self.uid,self.editor.j.rev):
            return self.notice.update_text('草稿或勾选已变化，请重新核对')
        choose(self.home,self.uid,self.day,updates)
        self.changed=True
        self.accept()

    def choose_one(self):
        s=self.selected()
        if not s:return
        source=capture_editor(self.editor,self.editor.j,[s])
        try:
            def lookup(progress,cancel):
                source.collect(cancel,all_options=True)
                return [descriptor(v) for v in source.options[s]]
            options=run(self,lookup,(),'只读取本地原件和作业')
            if not options:
                return self.notice.update_text('没有可用的同日资料。可查看历史参考，或预览补取范围。')
            dlg=QDialog(self)
            dlg.setObjectName('strategyPickSource')
            dlg.setWindowTitle('选择本店同日依据 · '+title(self.stores,s))
            body=QVBoxLayout(dlg)
            body.addWidget(Brief('仅本次试算采用。范围或价格条件变化时重新核对，原日常不变。'))
            table=Table(dlg)
            table.show_rows(('来源','业务日','原记录时间','可核验范围','作业编号','依据摘要'),
                range(len(options)),lambda n:(options[n]['label'],options[n]['day'],options[n].get('at'),
                '核对库存及整店输入' if options[n]['full'] else '仅库存',options[n]['number'],options[n]['sha']))
            body.addWidget(table,1)
            body.addWidget(PageBar(table))
            body.addLayout(row(button('按优先级选择',lambda:dlg.done(2)),None,button('返回',dlg.reject),
                        button('采用选中依据',lambda:dlg.accept() if table.current() is not None else None)))
            fit_dialog(dlg,1020,550)
            try:
                rc=dlg.exec()
                if rc:
                    self.apply_choice({s:options[table.current()] if rc==1 else None})
            finally:
                dlg.deleteLater()
        except Exception as exc:
            self.notice.update_text(str(exc))

    def preview(self,i):
        ids=[self.selected()] if i==3 else list(self.batches[i])
        if not ids or not ids[0] or self.editor.trial_active:return
        try:
            def prepare(progress,cancel):
                return plan(self.path,self.day,self.r,ids,cancel,update=i==3)
            rows=run(self,prepare,(),'核对本地输入和原任务')
            pane=FetchPreview(self,rows)
            try:
                pane.exec()
                if pane.touched:
                    self.last=read(self.home,'fetch',signature(self.uid)) or {}
                    self.table.rows.cache.clear()
                    self.table.viewport().update()
                    if pane.approved:
                        self.apply_choice(pane.approved)
                    else:
                        self.notice.update_text('已保留原任务与上次依据，请查看补取说明或沿原记录继续。')
            finally:
                pane.deleteLater()
        except Exception as exc:
            self.notice.update_text(str(exc))

    def open_history(self):
        if self.r.get('view_only'):
            try:
                self.r=self.editor.freeze_marked(self.editor.capture(),self.r['keys'])
                self.show_review()
            except Exception as exc:
                self.notice.update_text('请重新核对本次范围 · '+str(exc)[:100])
                return
        source=capture_editor(self.editor,self.editor.j,self.r['pairs'])
        source.catalog=self.editor.catalog
        view=QDialog(self)
        view.setObjectName('strategyHistoryStock')
        view.setWindowTitle('历史库存参考 · 独立于今日')
        body=QVBoxLayout(view)
        dates=QComboBox()
        dates.addItem('各店最近一次','')
        status=Brief('只按所选历史库存和现行匹配售价作参考。不会填入今日数据。')
        body.addLayout(row(dates,status))
        summary_table,detail=Table(view),Table(view)
        summary_table.setMaximumHeight(165)
        body.addWidget(summary_table)
        body.addWidget(PageBar(summary_table))
        body.addWidget(detail,1)
        body.addWidget(PageBar(detail))
        body.addLayout(row(None,button('返回资料',view.accept)))

        def render():
            try:
                groups,rows=run(view,history,(source,self.r,dates.currentData()),'按历史日期核对库存')
                summary_table.show_rows(('历史业务日','门店数','涉及组数','库存已核','已估货值组数','保障净增货值','价格依据'),
                      sorted(groups,reverse=True),lambda d:(d,len(groups[d]['stores']),groups[d]['pairs'],
                       groups[d]['known'],groups[d]['priced'],amount(groups[d]['total']) if groups[d]['priced'] else '待核',
                       self.day+' 所用仓资料'))
                detail.show_rows(('历史日期','门店','商品','编码','库存位置','步长','目标保障','现行售价','保障货值变化',
                       '原作业','判断依据'),range(len(rows)),lambda n:(rows[n][0],title(self.stores,rows[n][1]),
                       product(self.editor.catalog,rows[n][2]),*rows[n][2:]))
                status.update_text(('历史单独参考，按本次仓资料估值，不计入今日。' if rows else '该范围没有可用的历史记录。'))
            except Exception as exc:
                status.update_text(str(exc))
        try:
            from strategy_archives import find
            def available(progress,cancel):
                items=find(self.path,self.day,set(self.r['pairs']),cancel,before=True)
                return sorted({a['day'] for entries in items.values() for a in entries},reverse=True)
            for day in run(self,available,(),'查找历史日期'):
                dates.addItem(day,day)
            dates.currentIndexChanged.connect(render)
            fit_dialog(view,1170,640)
            render()
            view.exec()
        except Exception as exc:
            self.notice.update_text(str(exc))
        finally:
            view.deleteLater()


class FetchPreview(QDialog):
    def __init__(self,view,rows):
        super().__init__(view)
        self.setObjectName('strategySupplement')
        self.setWindowTitle('核对本次补取范围 · 日常作业不变')
        self.view,self.data=view,rows
        self.touched=False
        self.approved={}
        self.marked=set()
        self.ready={s for s,r in rows.items() if r['action']!=BLOCK}
        body=QVBoxLayout(self)
        self.caption=Brief()
        body.addWidget(self.caption)
        self.notice=Brief('仅补取选中门店。原件优先，已受理按原任务核对。仅在策略试算中使用，不签发、不下单。')
        body.addWidget(self.notice)
        self.table=Table(self)
        body.addWidget(self.table,1)
        body.addWidget(PageBar(self.table))
        self.run=button('确认补取勾选',self.start)
        self.pick=button('勾选全部可办理店',lambda:self.toggle(True))
        self.clear=button('清空勾选',lambda:self.toggle(False))
        body.addLayout(row(self.pick,self.clear,None,button('返回',self.reject),self.run))
        self.table.rows.checkedChanged.connect(self.status)
        self.render()
        fit_dialog(self,1160,650)

    def render(self):
        def present(s):
            r=self.data[s]
            return (title(self.view.stores,s),s,r.get('state') or r['action'],r['day'],
                r.get('message') or r['detail'],r['reason'],r['source'],r['command'],r['task'])
        self.table.show_rows(('门店','门店编码','预计动作或结果','业务日','办理说明','缺项','原依据','原采集编号','导出任务号'),
                    self.data,present,self.marked,widths=(58,203,125,152,125,284,240,180,235,215))
        self.status()

    def toggle(self,on):
        self.marked.clear()
        if on:self.marked.update(self.ready)
        self.table.viewport().update()
        self.status()

    def status(self):
        selected=self.marked&self.ready
        count=Counter(self.data[s]['action'] for s in selected)
        self.caption.update_text(f"本次 {len(self.data)} 店 · 可办理 {len(self.ready)} · 勾选 {len(selected)} · "
            f"只验原件 {count[LOCAL]} · 沿原任务 {len(selected)-count[NEW]-count[LOCAL]} · 新取 {count[NEW]}")
        self.run.setEnabled(bool(selected) and self.marked<=self.ready and not self.touched)
        self.run.setText('确认办理 '+str(len(selected))+' 店')
        if not self.marked<=self.ready:
            self.notice.update_text('勾选含只核对缺项的门店，请取消该店勾选或点「勾选全部可办理店」。')

    def start(self):
        if self.touched or not self.marked or self.marked-self.ready:return
        selected={s:self.data[s] for s in self.data if s in self.marked}
        v=self.view
        if (v.editor.j.rev!=v.r['key'][1] or v.editor.trial_active or v.owner.host.readonly
            or v.owner.host.closing):
            return self.notice.update_text('作业或权限发生变化，请返回重新核对。')
        self.touched=True
        for btn in (self.run,self.pick,self.clear):
            btn.setEnabled(False)
        try:
            answer=run(self,perform,(v.path,v.home,v.uid,v.day,selected,v.owner.host.aoxiang_workflows),
                       '核对原任务并补取勾选门店')
            self.data.update(answer)
            self.approved={s:i['choice'] for s,i in answer.items() if i.get('state')=='已核实'}
            self.render()
            n=len(self.approved)
            self.notice.update_text(f'已核实 {n}/{len(selected)} 店。其余店保留原依据，原因和原编号见表格。')
            if n==len(selected):
                self.accept()
        except Exception as exc:
            self.notice.update_text('已保留原依据和已登记编号，返回后可沿原记录核对。'+str(exc)[:120])
