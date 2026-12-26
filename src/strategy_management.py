"""Read-only strategy navigation. Only explicit actions open a configuration job."""
from collections import Counter, defaultdict
from contextlib import closing
from functools import partial

from PySide6.QtCore import Qt,QDate,QSignalBlocker,Signal,QTimer
from time import monotonic
from PySide6.QtWidgets import (QVBoxLayout,QDialog,QDateEdit,QFileDialog,QWidget,QInputDialog,
                                QSplitter,QTextBrowser,QButtonGroup,QHBoxLayout,QMessageBox)
from business_ui import run
from daily_desk import row,Brief,menu_button
from configuration_ui import fit_dialog
from product_catalog_picker import Picker
from product_catalog_tasks import LatestRead,manager
from product_strategy_editor import StorePicker
from product_strategy_ui import StrategyServices,roster,filing,effective_table
from replenishment_plans import Repository
from runtime_support import checkpoint
from work_repository import today,read_connection,loads
from strategy_job import (ACTIONS,ADD,TEMP,RESUME,STOP,Job,describe,load_job,drafts,
                          pair_of,ARCHIVE,unpack,abandon)
from product_strategy_batch import Scope
from strategy_analysis import evidence,analyze
from strategy_configure import Editor,when
from strategy_tables import Table,PageBar,edit,choice,title,fmt
from ui_controls import button,label
import product_strategies as rules


def read_view(repo,day,history,catalog,results,cancel,*,review=False):
    shops=roster(repo.path)
    records=repo.list(as_of=day)
    by_pair=rules.grouped(records)
    stats={}
    enabled={}
    facts={}
    report=None
    if history:
        with closing(read_connection(repo.path)) as db:
            rows=[loads(v) for v, in db.execute('SELECT payload FROM product_holding_versions')] if rules.exists(db) else []
            rows.sort(key=lambda x:(x['saved'],x['revision']),reverse=True)
    elif review:
        from strategy_attainment import bounds,load,row_key
        rows=records
        targets=bounds(rows,day)
        report=load(repo,day,catalog,results,lambda _:None,cancel,frozen_rules=targets)
        for pair,entries in by_pair.items():
            if pair in targets:
                enabled[pair]=[p for p in entries if rules.status(p,day)=='生效中' and rules.has_bounds(p)]
        for v in report['rows']:
            pair=row_key(v)
            stats[pair]=dict(v,new=(v['low'],v['high']))
    else:
        rows=records
        from scheduled_snapshots import Reference,identity_for
        from strategy_analysis import stock_guard
        from strategy_trial_store import read,folder,restore_facts
        needed=defaultdict(set)
        for s,k in by_pair:
            needed[s].add(k)
        for s in needed.keys() & results.keys():
            checkpoint(cancel)
            skus=needed[s]
            pinned=isinstance(identity_for(results,s),Reference)
            if pinned:
                try:
                    key=stock_guard(results,s,skus,day,catalog,cancel)
                    retained=read(folder(repo),'inventory',key)
                except (ValueError,OSError):
                    # A missing/corrupt task cannot invalidate the policy ledger.
                    continue
                if retained and retained['store']==s and retained['basis']==key:
                    facts.update({(s,k):v for k,v in restore_facts(retained['facts']).items()})
                    continue
            try:
                src=results[s]
            except (ValueError,KeyError,OSError):
                continue
            facts.update({(s,k):v for k,v in evidence(src,s,skus,catalog,day,cancel).items()})
        for i,(pair,entries) in enumerate(by_pair.items()):
            if not i%256:
                checkpoint(cancel)
            active=[p for p in entries if rules.status(p,day)=='生效中' and rules.has_bounds(p)]
            if active:
                enabled[pair]=active
            terms=rules.range_for(active)
            stats[pair]=analyze((terms,terms),facts.get(pair,{}))
    return shops,rows,by_pair,enabled,stats,day,history,report


def audit_rows(path,ident,version,progress,cancel):
    with closing(read_connection(path)) as db:
        if not db.execute('SELECT 1 FROM sqlite_schema WHERE name=?',(ARCHIVE,)).fetchone():
            return []
        for token,stamp,info in db.execute(f'SELECT token,stamp,details FROM {ARCHIVE} ORDER BY stamp DESC'):
            checkpoint(cancel)
            a=unpack(info)
            for number,item,n,_ in a['saved']:
                if item==ident and n==version:
                    return [token,stamp,a['job'],len(a['submitted']),number,
                        [f'{when}  {why}  {patch}' for key,when,why,patch in a['corrections'] if key==number]]
    return []


def initial_view(repo,day,cancel):
    """Publish a usable rule list before any store workbook is parsed."""
    shops=roster(repo.path)
    checkpoint(cancel)
    records=repo.list(as_of=day)
    by_pair=rules.grouped(records)
    active={}
    stats={}
    pending={}
    for i,(pair,entries) in enumerate(by_pair.items()):
        if i%1024==0:checkpoint(cancel)
        selected=[p for p in entries if rules.status(p,day)=='生效中' and rules.has_bounds(p)]
        if not selected:continue
        active[pair]=selected
        first=selected[0]
        limits=(first['minimum'],first.get('maximum')) if len(selected)==1 else rules.range_for(selected)
        if first.get('managed'):limits=(None,None)
        if limits not in pending:
            pending[limits]=dict(new=limits,low=limits[0],high=limits[1],state='核对中',issue='正在核实本地库存依据',
                                 flags='',source='',at='',task='',command='',prior=None)
        stats[pair]=pending[limits]
    return shops,records,by_pair,active,stats,day,False,None


def stock_projection(repo,day,catalog,items,records,progress,cancel):
    from strategy_attainment import load,bounds,row_key
    targets=bounds(records,day)
    checkpoint(cancel)
    report=load(repo,day,catalog,items,progress,cancel,frozen_rules=targets)
    checkpoint(cancel)
    data={}
    for v in report['rows']:
        data[row_key(v)]=dict(v,new=(v['low'],v['high']))
    return report,data


class Management(StrategyServices):
    reading=Signal(int,str)
    def __init__(self,host):
        super().__init__(host)
        self.host,self.manager=host,manager(host)
        self.repo=rules.Repository(host.work_repository.path)
        self.stores={}
        self.configured_stores=set()
        self.records=[]
        self.ledger={}
        self.effective={}
        self.data={}
        self.day=today()
        self.store_set=()
        self.sku_set=()
        self.ready=False
        self.history_view=False
        self.receipt=''
        self.operator=''
        self.ticked=set()
        self.lookup={}
        self.stock=None
        self.browsable=False
        self.showing=None
        self.stock_id=None
        self.stock_loader=LatestRead(self)
        self.stock_loader.ready.connect(self.adopt_stock)
        self.reading.connect(self.advance)
        self.stock_timer=QTimer(self)
        self.stock_timer.setInterval(1000)
        self.stock_timer.timeout.connect(self.show_progress)
        self.loader=LatestRead(self)
        self.loader.ready.connect(self.adopt)
        self.search_wait=when(self,160,self.render)
        self.manager.loaded.connect(self.catalog_ready)
        self.manager.load_error.connect(self.catalog_error)
        self.mode=0
        layout=QVBoxLayout(self)
        layout.setContentsMargins(0,0,0,0)
        layout.setSpacing(6)
        tabs=[]
        for i,t in enumerate(('有效策略','全部策略记录','历史变更')):
            x=button(t,lambda _,n=i:self.switch(n))
            x.setCheckable(True)
            tabs.append(x)
        self.tabs=tabs
        tabs[0].setChecked(True)
        self.date=QDateEdit()
        self.date.setCalendarPopup(True)
        self.date.setDisplayFormat('yyyy-MM-dd')
        self.date.setDate(QDate.fromString(self.day,'yyyy-MM-dd'))
        self.date.dateChanged.connect(self.reload)
        import strategy_import_ui as guided
        self.export_btn=menu_button('导出',[
            ('下载七列模板',lambda:self.perform(lambda:guided.download(self))),
            ('下载原维护模板（13 列）',lambda:self.perform(lambda:self.export('template',()))),
            ('导出当前范围',lambda:self.perform(lambda:self.export('filtered',self.visible_policies()))),
            ('导出全部策略',lambda:self.perform(self.export_all)),
            ('当前有效库存上下限',lambda:self.perform(lambda:self.export('effective',self.effective_export())))])
        self.reopen=button('未完成作业',lambda:self.perform(self.restore))
        self.last_import=button('导入回执',lambda:self.perform(lambda:guided.receipt(self)))
        from strategy_adjustment_ui import history as adjustments
        self.last_adjustment=button('调整回执',lambda:self.perform(lambda:adjustments(self)))
        from strategy_box_ui import inspect
        from strategy_plan_ui import open_hub
        self.plans=button('批量设置上下限',lambda:self.perform(lambda:open_hub(self)),True)
        self.box_review=button('箱规风险',lambda:self.perform(lambda:inspect(self)))
        layout.addLayout(row(*tabs,self.plans,self.box_review,None,label('业务日期'),self.date,self.last_import,self.last_adjustment,self.reopen,self.export_btn))
        self.metrics=label('正在读取本地策略','consoleHeading')
        layout.addWidget(self.metrics)
        from strategy_attainment_ui import Bar
        self.stock_bar=Bar(self)
        layout.addWidget(self.stock_bar)
        self.dim=choice(('店品明细','按门店查看','按商品查看'))
        self.dim.currentIndexChanged.connect(self.render)
        from strategy_metrics_ui import show as metrics_view
        self.dim.hide()
        self.metrics_btn=menu_button('经营汇总',[(name,partial(self.perform,partial(metrics_view,self,i)))
                       for i,name in enumerate(('按策略汇总','按门店汇总','按商品汇总'))])
        self.store_btn=button('门店范围',lambda:self.perform(self.select_stores))
        self.sku_btn=button('商品和标签',lambda:self.perform(self.select_skus))
        self.search=edit('门店、商品、标签、编号、原因、经办人')
        self.search.textChanged.connect(lambda *_:self.search_wait.start())
        self.group=choice(('全部','长期策略','临时策略','即将到期','未达下限','超出上限','策略冲突','重叠策略',
                           '资料待核','已停用','待生效','已到期','生效中','已达成','箱规适配达成','未达成明细'))
        self.group.currentIndexChanged.connect(self.render)
        self.fields=menu_button('字段',[])
        layout.addLayout(row(self.metrics_btn,self.dim,self.store_btn,self.sku_btn,self.group,self.search,self.fields,button('重置',self.reset)))
        self.toolbar=QWidget()
        self.action_btn={}
        for t in ACTIONS:
            self.action_btn[t]=button('新增或更新' if t==ADD else t,lambda _,a=t:self.perform(lambda:self.begin(a)),t==ADD)
        self.import_btn=button('导入 Excel',lambda:self.perform(self.import_xls))
        self.toolbar.setLayout(row(*self.action_btn.values(),self.import_btn,None,
                    button('勾选筛选结果',self.select_all),button('取消勾选',self.reset_checks)))
        layout.addWidget(self.toolbar)
        self.history_bar=QWidget()
        self.hist_action=choice(('全部操作','新建','编辑','停用','恢复','删除','预约退出','取消预约','恢复已删除','撤销 · 还原原值','删除并转移','仅清除一侧','删除独立调整','只结束临时'))
        self.hist_action.currentIndexChanged.connect(self.render)
        self.hist_begin=edit('起始日期')
        self.hist_end=edit('截止日期')
        for x in (self.hist_begin,self.hist_end):
            x.setMaximumWidth(160)
            x.textChanged.connect(lambda *_:self.search_wait.start())
        self.history_bar.setLayout(row(self.hist_action,self.hist_begin,self.hist_end,None,
            button('查看提交及修正记录',lambda:self.perform(self.audit)),
            button('导出所选版本的原件',lambda:self.perform(self.original))))
        self.history_bar.hide()
        layout.addWidget(self.history_bar)
        self.table=Table(self)
        self.table.setObjectName('strategyManagement')
        self.table.rows.checkedChanged.connect(self.counts)
        self.table.selectionModel().currentChanged.connect(self.detail)
        self.side=QTextBrowser()
        self.side.setMinimumWidth(185)
        split=QSplitter()
        split.addWidget(self.table)
        split.addWidget(self.side)
        split.setSizes([970,265])
        split.setStretchFactor(0,1)
        from joined_filter_ui import Surfaces
        self.joined=Surfaces(self,layout,'strategy.management',self.render)
        layout.addWidget(split,1)
        self.pages=PageBar(self.table,'  ·  勾选筛选结果、导出当前范围均含全部页')
        self.table.rows.modelReset.connect(self.detail)
        layout.addWidget(self.pages)
        self.count=Brief()
        self.note=Brief()
        self.transfer=button('导出可应用策略清单',lambda:self.perform(lambda:guided.transfer(self)))
        self.transfer.hide()
        from strategy_lifecycle_ui import from_current,view_archive
        self.remove_btn=button('删除策略',lambda:self.perform(lambda:from_current(self)))
        self.recycle=button('回收站 / 撤销',lambda:self.perform(lambda:view_archive(self)))
        self.remove_btn.setToolTip('勾选可见的原记录。可跨页或预约退出，影响预览不会写入。')
        self.recycle.setToolTip('恢复已删除策略、取消预约、按原批次撤销、查看办理回执')
        layout.addLayout(row(self.count,None,self.remove_btn,self.recycle,self.transfer,button('所选记录历史',lambda:self.perform(self.line_history)),
                             button('详情',lambda:self.side.setVisible(not self.side.isVisible()))))
        layout.addWidget(self.note)

    def local_key(self):
        path=self.repo.path
        def key(p):
            try:
                st=p.stat()
                return st.st_size,st.st_mtime_ns,st.st_ino
            except OSError:return None
        return (self.date.date().toString('yyyy-MM-dd'),key(path),key(path.with_name(path.name+'-wal')),
                key(path.parent/'store_supply.json'))

    def entered(self):
        if not self.host.readonly:
            from strategy_trial_store import idle_maintenance
            idle_maintenance(self.repo)
        if self.mode==0 and self.showing==0 and self.local_key()==self.rule_key:
            # Re-entry only. Explicit Refresh and every post-save reload always reread the ledger.
            if self.ready:
                self.stock_id=None
                self.start_stock()
        else:self.reload()
        if not self.manager.loading and not self.manager.schedule_timer.isActive():
            self.manager.schedule()

    def capture_items(self):
        h=self.host
        from final_list_preparation import captured_results
        return captured_results(h.results,tuple(h.results)) if self.day==h.job_day and not h.input_dirty else {}

    def reload(self,*_):
        self.stock_loader.stop()
        self.stock_timer.stop()
        self.ready=self.browsable=False
        self.showing=self.stock_id=None
        from strategy_lifecycle import binding
        self.life_tenant=binding(self.repo.path)
        self.rule_key=self.local_key()
        self.day=self.rule_key[0]
        self.toolbar.setEnabled(False)
        self.remove_btn.setEnabled(False)
        self.history_bar.setEnabled(False)
        self.stock_bar.setEnabled(False)
        self.note.update_text((self.receipt+'  ·  ' if self.receipt else '')+'正在读取本地策略…')
        if self.mode==0:
            day=self.day
            self.stock_bar.title.setText('先读取策略，再核对本地库存。不会向平台发起采集。')
            self.loader.submit(lambda cancel:initial_view(self.repo,day,cancel))
        else:
            args=self.repo,self.day,self.mode==2,self.manager.data,self.capture_items()
            self.loader.submit(lambda cancel:read_view(*args,cancel))

    def adopt(self,reply,error):
        if error:
            self.metrics.setText('本地策略读取失败，请刷新重试')
            return self.message(error)
        self.stores,self.records,self.ledger,self.effective,self.data,self.day,self.history_view,self.stock=reply
        self.configured_stores={s for s,k in self.ledger}
        self.browsable=True
        self.showing=self.mode
        self.ready=self.mode!=0
        self.toolbar.setEnabled(True)
        self.remove_btn.setEnabled(not self.host.readonly)
        self.history_bar.setEnabled(True)
        self.reopen.setText(f'未完成作业 ({len(drafts(self.repo))})')
        self.render()
        if self.mode==0:self.start_stock()

    def catalog_ready(self,data):
        if self.showing==0:self.start_stock()
        elif self.showing==1:self.reload()

    def catalog_error(self,msg):
        if self.showing==0 and self.manager.data is None:
            self.stock_timer.stop()
            self.stock_bar.title.setText('商品目录未就绪，请刷新重试 · '+str(msg))
        self.message(msg)

    def advance(self,serial,text):
        if serial==self.stock_loader.serial and self.stock_timer.isActive():
            self.stage=text
            self.show_progress()

    def show_progress(self):
        self.stock_bar.title.setText(f'{self.stage}  ·  已用 {int(monotonic()-self.started)} 秒  ·  可查看、编辑策略或切换页面，无需反复刷新')

    def start_stock(self):
        catalog=self.manager.data
        if self.stock_id is not None and self.stock_id is catalog:return
        self.stock_loader.stop()
        self.ready=False
        self.stock_id=catalog
        self.started=monotonic()
        self.stage='正在核对本地库存' if catalog else '正在读取本地商品目录'
        self.stock_bar.setEnabled(False)
        for state,control in self.stock_bar.cards.items():control.setText(state)
        self.stock_timer.start()
        self.show_progress()
        if catalog is None:
            if self.manager.error:self.catalog_error(self.manager.error)
            return
        args=self.repo,self.day,catalog,self.capture_items(),self.records
        serial=self.stock_loader.serial+1
        self.stock_loader.submit(lambda cancel:stock_projection(*args,lambda text:self.reading.emit(serial,text),cancel))

    def adopt_stock(self,result,error):
        self.stock_timer.stop()
        if error:
            self.stock_id=None
            self.stock_bar.title.setText('库存核查未完成，请点右上角刷新 · '+str(error))
            return
        if self.showing!=0 or self.mode!=0 or self.host.closing:return
        pos=self.table.position()
        self.stock,self.data=result
        self.ready=True
        self.stock_bar.setEnabled(True)
        self.render()
        self.table.restore(pos)

    def preselect(self,shops):
        self.store_set=shops
        self.render()

    def message(self,msg):
        self.note.update_text(str(msg))
        self.note.setToolTip(str(msg))

    def switch(self,i):
        self.mode=i
        for n,x in enumerate(self.tabs):
            x.setChecked(n==i)
        self.ticked.clear()
        self.toolbar.setVisible(i!=2)
        self.remove_btn.setVisible(i!=2)
        self.box_review.setVisible(i==0)
        self.metrics_btn.setVisible(i==0)
        self.dim.setVisible(i!=0)
        self.plans.setVisible(i==0)
        self.stock_bar.setVisible(i==0)
        if i!=0 and self.group.currentText() in ('已达成','箱规适配达成','未达成明细'):
            with QSignalBlocker(self.group):self.group.setCurrentIndex(0)
        self.transfer.setVisible(i==1)
        self.history_bar.setVisible(i==2)
        self.group.setVisible(i!=2)
        self.export_btn.setVisible(i!=2)
        self.reopen.setVisible(i!=2)
        if self.showing!=i:
            self.reload()
        else:
            self.render()

    def select_stores(self):
        picker=StorePicker(self,self.stores,preselected=self.store_set,
          plans=Repository(self.repo.path).list(),configured=self.configured_stores)
        if picker.exec():
            self.store_set=tuple(picker.result_values)
            self.render()

    def select_skus(self):
        picker=Picker(self,self.host,preselected=self.sku_set,allow_empty=True)
        if picker.exec():
            self.sku_set=tuple(picker.result_values)
            self.render()

    def reset(self):
        if self.joined.active and self.joined.active.plan: self.joined.active.clear()
        self.store_set=self.sku_set=()
        self.search.clear()
        self.hist_begin.clear()
        self.hist_end.clear()
        self.hist_action.setCurrentIndex(0)
        self.group.setCurrentIndex(0)
        self.render()

    def counts(self):
        hidden=len(self.ticked-self.lookup.keys())
        self.count.update_text(f'当前 {len(self.lookup):,} 行  ·  勾选 {len(self.ticked):,} 行  ·  高亮只看详情'
                               +(f' · 筛选外 {hidden:,}，办理前先核对' if hidden else ''))

    def show_checks(self):
        # The model holds the same set across pages. Rebuilding resets page, sort and focus.
        model=self.table.rows
        if model.checkable and model.rowCount():
            from PySide6.QtCore import Qt
            model.dataChanged.emit(model.index(0,0),model.index(model.rowCount()-1,0),
                                   [Qt.ItemDataRole.CheckStateRole])
        self.counts()

    def select_all(self):
        if self.search_wait.isActive():
            self.render()
        self.ticked.update(self.lookup)
        self.show_checks()

    def reset_checks(self):
        self.ticked.clear()
        self.show_checks()

    def detail(self,*_):
        listed=self.lookup.get(self.table.current(),[])
        if not listed:
            self.side.setPlainText('点击一行查看具体规则。\n\n批量办理请勾选。未选对象时，可先选动作再定范围。')
            return
        p=listed[0]
        pair=pair_of(p)
        lines=[title(self.stores,pair[0]),p['product'],p['sku'],'']
        if self.mode!=2:
            d=self.data[pair]
            lines+=['有效下限 / 上限   '+rules.range_text(*d['new']),'库存位置   '+fmt(d.get('position')),
                    '供货仓   '+fmt(d.get('wh')),'资料日期   '+fmt(d.get('date',self.day)),'']
        if self.mode==0:
            v=self.data[pair]
            lines=[v['state'],v['issue'] or v['flags'],v['source']+'  '+v['at'],
                   '原任务 '+(v['task'] or v['command'] or '—'),
                   ('核对策略上下限与商品单位' if v['rule_issue'] or '单位' in v['issue'] else
                    '仅补取缺失资料，或在「依据与记录」核对来源' if v['issue'] else '库存核查不含采购精算'),*lines]
        if p.get('managed'):
            from strategy_plan_ui import about
            lines.insert(0,about(p,self.day))
        for r in (listed if self.mode==2 else self.ledger[pair]):
            lines.extend([rules.status(r,self.day)+'  '+describe(r),'经营原因   '+r['reason'],
                       r['operator']+'  '+r['saved'],r['id'],''])
        self.side.setPlainText('\n'.join(lines))

    def effective_export(self):
        pairs={pair_of(p) for p in self.visible_policies()}
        current=[r for r in rules.effective_rows((p for pair in pairs for p in self.ledger[pair]),self.day)]
        resolved=[]
        for store,sku,interval,records in current:
            if any(r.get('managed') for r in records):
                datum=self.data.get((store,sku),{})
                if self.mode or not self.ready or datum.get('rule_issue') or not datum.get('new'):
                    raise ValueError('请在有效策略中完成本批箱规核对后导出，缺资料可导出达成情况')
                interval=datum['new']
            resolved.append((store,sku,interval,records))
        return [(self.day,*v) for v in effective_table(resolved,self.stores)]

    def visible_policies(self):
        return [r for entries in self.lookup.values() for r in entries]

    def render(self,*_):
        if not self.browsable:
            return
        self.search_wait.stop()
        self.store_btn.setText('门店范围'+(f' {len(self.store_set)}' if self.store_set else ''))
        self.sku_btn.setText('商品和标签'+(f' {len(self.sku_set)}' if self.sku_set else ''))
        stores,skus=set(self.store_set),set(self.sku_set)
        terms=self.search.text().casefold().split()
        group=self.group.currentText()
        lookup={}
        cat=self.manager.data
        def matches(p):
            s,k=pair_of(p)
            if (stores and s not in stores) or (skus and k not in skus):
                return False
            if terms:
                prod=cat.products.get(k) if cat else None
                block=' '.join([s,title(self.stores,s),k,p['product'],p['name'],p['reason'],p['operator'],p['id'],prod.search if prod else '']).casefold()
                if not all(t in block for t in terms):
                    return False
            if self.mode==2:
                date=p['saved'][:10]
                return ((not self.hist_action.currentIndex() or self.hist_action.currentText()==p['action'])
                         and (not self.hist_begin.text() or date>=self.hist_begin.text())
                         and (not self.hist_end.text() or date<=self.hist_end.text()))
            if group=='全部':
                return True
            d=self.data[s,k]
            if self.mode==0 and group in ('资料待核','已达成','箱规适配达成','未达成明细','未达下限','超出上限'):
                return (d['state'] in ('未达下限','超出上限')) if group=='未达成明细' else d['state']==group
            return {'长期策略':not p['end'],'临时策略':bool(p['end']),'即将到期':rules.expiring(p,self.day),
                '策略冲突':rules.conflicted(*d['new']),'重叠策略':len(self.effective.get((s,k),()))>1,
                '资料待核':d.get('position') is None or d.get('price') is None,
                '未达下限':(d.get('gap') or 0)>0,'超出上限':(d.get('over') or 0)>0}.get(group,rules.status(p,self.day)==group)

        # The aggregated stock range still needs all its underlying terms.
        # Mutations, unlike that display, are restricted to the matching IDs.
        self.life_matches=matches
        if self.mode==0:
            lookup=(self.effective if not (terms or stores or skus) and group=='全部' else
                    {k:r for k,r in self.effective.items() if any(matches(p) for p in r)})
        else:
            for p in self.records:
                if self.mode!=2 and p.get('closed_by'):continue
                if matches(p):
                    lookup[p['id'],p['revision']]=[p]
        axis=self.dim.currentIndex() if self.mode!=0 else 0
        def sort(k):
            s,p=pair_of(lookup[k][0])
            return (p,s) if axis==2 else (s,p)
        keys=sorted(lookup,key=sort) if axis else list(lookup)
        if self.ticked:
            self.ticked.intersection_update(self.effective if self.mode==0 else
                                            ((p['id'],p['revision']) for p in self.records))
        if self.mode==0:
            from strategy_attainment import PACK_COLUMNS
            heads=('门店','商品','商品编码','有效下限','有效上限','可用库存','有效在途','库存位置','保障缺口','超上限',
                   '临时规则','冲突','生效规则','门店编码','库存达成','原因与提示','资料时点','来源','上次位置（参考）',*PACK_COLUMNS.values())
            def vals(pair):
                r=lookup[pair]
                s,k=pair
                d=self.data[pair]
                return (title(self.stores,s),r[0]['product'],k,*('待核' if r[0].get('managed') and (d.get('rule_issue') or d.get('state')=='核对中') else '未设置' if x is None else x for x in d['new']),
                        d.get('available'),d.get('transit'),d.get('position'),
                        '未设置' if d['low'] is None else d.get('gap'),'未设置' if d['high'] is None else d.get('over'),
                        '有' if any(p['end'] for p in r) else '无','有' if rules.conflicted(*d['new']) else '无',
                        '、'.join(describe(p) for p in r),s,d['state'],d['issue'] or d['flags'] or '—',d['at'] or '待核',d['source'] or '—',d['prior'] if d['prior'] is not None else '—',*(d.get(t) for t in PACK_COLUMNS))
        else:
            heads=('门店','商品','商品编码','状态','原定区间','生效日','截止日','经营原因','操作','维护人员','版本','策略身份',
                   '策略名称','创建时间','更新时间','门店编码','导入原件')
            def vals(k):
                p=lookup[k][0]
                return (title(self.stores,p['store']),p['product'],p['sku'],(rules.status(p,self.day)+' · '+p['retirement']['on']+'退出' if p.get('retirement') else rules.status(p,self.day)),
                    rules.range_text(p['minimum'],p.get('maximum')),p['start'],p['end'] or '长期',p['reason'],
                    p['action'],p['operator'],p['revision'],p['id'],p['name'],p['created'],p['saved'],p['store'],
                    p.get('source',{}).get('name','—'))
        from joined_strategy import management_filter
        keys=management_filter(self,heads,keys,vals,axis)
        self.lookup=lookup if not axis and len(keys)==len(lookup) else {k:lookup[k] for k in keys}
        lookup=self.lookup
        if axis:
            key=lambda ident:pair_of(lookup[ident][0])[axis-1]
            sizes=Counter(key(k) for k in keys)
            fn=vals
            vals=lambda k:(sizes[key(k)],*fn(k))
            heads=(('本店行数' if axis==1 else '本商品行数'),*heads)
        self.table.show_rows(heads,keys,vals,self.ticked if self.mode!=2 else None)
        if self.table.last>=0:
            self.table.order(self.table.last,self.table.desc)
        self.action_btn[RESUME].setToolTip('恢复已停用的原记录。不会延长有效期。')
        self.fields.menu().clear()
        for i,h in enumerate(self.table.rows.headers):
            if not h or h=='勾选':
                continue
            opt=self.fields.menu().addAction(h)
            opt.setCheckable(True)
            opt.setChecked(not self.table.isColumnHidden(i))
            opt.toggled.connect(lambda yes,c=i:self.table.setColumnHidden(c,not yes))
        if self.mode!=2:
            pairs=lookup.keys() if self.mode==0 else {pair_of(group[0]) for group in lookup.values()}
            self.metrics.setText(f'门店 {len({p[0] for p in pairs}):,}    商品 {len({p[1] for p in pairs}):,}    '
                f'有效店品 {len(pairs & self.effective.keys()):,}    临时 {sum(bool(p["end"]) for a in lookup.values() for p in a):,}    '
                f'即将到期 {sum(rules.expiring(p,self.day) for a in lookup.values() for p in a):,}    '
                f'冲突 {sum(rules.conflicted(*self.data[p]["new"]) for p in pairs):,}')
        else:
            self.metrics.setText(f'历史变更  {len(lookup):,} 条 · 只读')
        if self.mode==0 and self.ready:self.stock_bar.render()
        self.counts()
        self.detail()
        empty='本范围尚无匹配策略，日常补货按其他有效规则执行。可点「新增策略」。'
        self.message(self.receipt or ('勾选可直接带入配置。多个来源请在全部策略记录中选准原规则。'
            if self.mode!=2 and lookup else '历史仅供查阅，选择具体版本可导出原件。' if self.mode==2 else empty))

    def begin(self,kind):
        if not self.browsable or self.mode==2:
            return
        if self.search_wait.isActive():
            self.render()
        if self.ticked - self.lookup.keys():
            return self.message('有勾选行在当前筛选外。请清除相应筛选再核对，或取消勾选后重选当前范围。')
        if kind==RESUME and not self.ticked:
            self.switch(1)
            self.group.setCurrentText('已停用')
            return self.message('勾选需要恢复的已停用记录，再点击恢复。不会自动延长原有效期。')
        job=Job(kind,today())
        selected=[]
        seen=set()
        if kind==RESUME and any(p['enabled'] for key in self.ticked for p in self.lookup[key]):
            return self.message('请在「全部策略记录 → 已停用」中勾选停用的规则。')
        if kind==STOP and any(not p['enabled'] for key in self.ticked for p in self.lookup[key]):
            return self.message('勾选中已有停用记录，请仅选择要停用的启用记录。')
        for key in self.table.rows.identities:
            if key not in self.ticked:
                continue
            entries=self.lookup[key]
            pair=pair_of(entries[0])
            if kind in (ADD,TEMP):
                if pair not in seen:
                    selected.append((pair,None))
            elif len(entries)>1:
                self.switch(1)
                self.store_set=(pair[0],)
                self.sku_set=(pair[1],)
                self.render()
                return self.message('此店品有多条生效策略，请勾选需要办理的具体记录。')
            else:
                selected.append((pair,entries[0]))
            seen.add(pair)
        if selected:
            job.seed(selected,self.ledger,records=True)
        else:
            job.resize(Scope(self.store_set,self.sku_set),self.ledger)
        self.open_job(job)

    def open_job(self,job):
        self.receipt=''
        from strategy_import_ui import Guided
        dialog=Guided(self,job) if job is None or job.form else Editor(self,job)
        try:
            done=dialog.exec()
        finally:
            dialog.deleteLater()
        if done:
            self.ticked.clear()
            self.reload()
        else:
            self.reopen.setText(f'未完成作业 ({len(drafts(self.repo))})')

    def restore(self):
        jobs=drafts(self.repo,versions=True)
        if not jobs:
            return self.message('暂无未完成配置。选择业务动作开始新作业。')
        d=QDialog(self)
        d.setObjectName('strategyResume')
        d.setWindowTitle('未完成配置作业')
        body=QVBoxLayout(d)
        body.addWidget(label('继续配置','consoleHeading'))
        body.addWidget(label('仅恢复最后成功保存的草稿。异常退出前尚未写入的输入可能丢失。草稿不影响日常补货。'))
        table=d.table=Table(d)
        # Use a separate width preference. A shared three-column table can otherwise
        # shrink every job title to the same few characters after the dialog opens.
        table.setObjectName('strategyResumeJobs')
        body.addWidget(table,1)
        body.addWidget(PageBar(table))
        d.marked=set()
        table.show_rows(('作业及范围','最后保存','草稿版本'),range(len(jobs)),
                        lambda i:jobs[i][1:],d.marked,widths=(54,540,230,100))
        d.scope=label('')
        d.scope.setTextFormat(Qt.TextFormat.PlainText)
        d.scope.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        body.addWidget(d.scope)
        table.doubleClicked.connect(lambda *_:d.accept())
        d.resume=button('继续配置',d.accept,True)
        d.drop=button('放弃选中草稿',lambda:d.done(2))
        def selected(*_):
            key=table.current()
            d.resume.setEnabled(key is not None)
            d.drop.setEnabled(key is not None)
            if key is None:
                d.scope.setText('请选择要继续的作业。')
                return
            uid,description,_,_=jobs[key]
            suffix=' · '+uid[:8]
            description=' '.join(description.removesuffix(suffix).split())
            if len(description)>112:
                description=description[:53]+'…'+description[-58:]
            d.scope.setText(f'已选作业 {uid[:8]}　{description}')
        table.selectionModel().currentChanged.connect(selected)
        table.rows.modelReset.connect(selected)
        table.setCurrentIndex(table.rows.index(0,0))
        from strategy_lifecycle_ui import cleanup
        def discard_many():
            result=cleanup(d,self,'job',{jobs[n][0]:jobs[n][3] for n in d.marked})
            if result:
                done,held=result
                self.reopen.setText(f'未完成作业 ({len(drafts(self.repo))})')
                self.message(f'已清理 {len(done)} 份草稿，保留 {len(held)} 份有关联回执的记录。')
                d.reject()
        d.clear_many=button('删除勾选草稿',lambda:self.perform(discard_many))
        def mark_all():
            d.marked.update(range(len(jobs)))
            table.viewport().update()
        body.addLayout(row(d.drop,button('勾选全部页',mark_all),d.clear_many,None,button('返回',d.reject),d.resume))
        fit_dialog(d,1070,430)
        table.horizontalHeader().setStretchLastSection(False)
        result=d.exec()
        i=table.current()
        d.deleteLater()
        if not result or i is None:
            return
        uid,description,_,version=jobs[i]
        if result==2:
            if QMessageBox.question(self,'放弃配置作业',description+'\n仅移除此作业的未提交内容，正式策略不变。确认放弃？',
                    QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)==QMessageBox.StandardButton.Yes:
                from strategy_lifecycle import binding,clean_drafts
                done,held=clean_drafts(self.repo,'job',{uid:version},binding(self.repo.path),self.operator or '本机放弃草稿')
                if held:return self.message('本作业已有关联回执，请保留原稿和已确认依据。')
                self.reopen.setText(f'未完成作业 ({len(drafts(self.repo))})')
                self.message('已放弃选中的草稿，其他作业与正式策略不变。')
            return
        def read(progress,cancel):
            return load_job(self.repo,uid)
        self.open_job(run(self,read,(),'恢复原配置与核对依据'))

    def import_xls(self):
        self.open_job(None)

    def focus_record(self):
        entries=self.lookup.get(self.table.current())
        if not entries or len(entries)>1:
            raise ValueError('请先在全部策略记录或历史变更中点选具体策略。')
        return entries[0]

    def line_history(self):
        self.history(self.focus_record()['id'])

    def original(self):
        src=self.focus_record().get('source')
        if not src:
            return self.message('这个版本由工作台录入，没有 Excel 原件。')
        path,_=QFileDialog.getSaveFileName(self,'导出留存原件',src['name'],'Excel (*.xlsx)')
        if path:
            run(self,filing,(self.repo.path,path,src['sha']),'导出原件')

    def audit(self):
        p=self.focus_record()
        record=run(self,audit_rows,(self.repo.path,p['id'],p['revision']),'核对提交范围')
        if not record:
            return self.message('旧版本无 V2 提交记录，可查原历史版本。')
        token,stamp,uid,count,n,steps=record
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.information(self,'提交与修正记录',f'{stamp}  /  作业 {uid[:8]}  /  回执 {token[:10]}\n核对 {count} 行 · 本行 {n}\n'+
                                '\n'.join(steps or ['未进行 Excel 原位修正']))
