"""Navigation and filters are views of the editing job, never formal submission limits."""
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from PySide6.QtCore import QSignalBlocker, QTimer, Qt

from strategy_job import ADD, ADJUST, TEMP, CLEAR, STOP, RESUME, pair_of, SIDES
from strategy_tables import title, product, analysis_table, amount


HEADERS=('店品','商品编码','涉及组数','原下限','原上限','新下限','新上限','待核或修正','拟有效区间','库存位置',
         '有效在途','理论缺口','预计增购金额','原记录','经营原因','生效日','截止日','操作','源行','门店编码','月销','可用',
         '出库步长','原保障量','拟保障量','保障量变化','保障货值变化','保障说明','仍差下限','资料来源','建议量变化')


LOCAL=(0,1,20,3,4,5,6,12,9,21,10,11,7,8,2,13,14,15,16,17,18,19,*range(22,len(HEADERS)))


def reorder(values,columns):
    return tuple(values[i] for i in columns)


def applies(row,criterion,metric,lo,hi,*,summary=False):
    if criterion==1 and (row.get('increase') or 0)<=0:
        return False
    if criterion==2 and (row.get('unmet' if summary else 'gap') or 0)<=0:
        return False
    if criterion==3 and not row.get('waiting' if summary else 'pending'):
        return False
    if criterion>=4:
        if summary:
            metric_name=('pack_risk','more','less','quick_count','simulated','stock_unknown','historical',
                         'sale_unknown','cost_unknown')[criterion-4]
            if not row.get(metric_name):
                return False
        elif not (row and (row.get('pack_risk'),(row.get('cover_delta') or 0)>0,(row.get('cover_delta') or 0)<0,
                    row.get('position') is not None and not row.get('historical') and not row.get('settled'),
                    row.get('settled'),row.get('position') is None,row.get('historical'),
                    row.get('sale') is None,row.get('price') is None)[criterion-4]):
            return False
    if metric and (lo is not None or hi is not None):
        value=row.get(('','cost','month','position')[metric])
        if value is None or lo is not None and value<lo or hi is not None and value>hi:
            return False
    return True


def transition(old,new):
    if new is None or new['cost'] is None:
        return '增购金额待核'
    if old is None or old['cost'] is None:
        return '已核增购 '+amount(new['cost'])
    if old['cost_known']!=old['count'] or new['cost_known']!=new['count']:
        return '部分已核 '+amount(new['cost'])+'（不比较缺值）'
    return f"{amount(old['cost'])} → {amount(new['cost'])}（{new['cost']-old['cost']:+,.2f} 元）"


class Projection:
    def restore_view(self):
        ctx=self.j.context
        self.locations=dict(ctx.get('locations',{}))
        self.local_seed=self.j.restored_baseline()
        if self.drill and not self.local_seed:
            # An older partial submission may have consumed every item of this view.
            self.drill=self.j.drill=None
            self.j.query=''
            self.locations={}
            ctx={}
        self._view=0 if self.drill else ctx.get('view',0)
        self.last=None
        self.reference=None
        self.simple=False
        self.refresh_id=0
        self.issue_key=None
        self.needs_top=False
        with QSignalBlocker(self.view),QSignalBlocker(self.scale):
            self.view.setCurrentIndex(self._view)
            self.scale.setCurrentIndex(self.j.scale)
        self.stack.setCurrentIndex(int(self._view!=0))
        self.apply_location(self.locations.get(self.where(),{'query':self.j.query,'scale':self.j.scale}))

    def where(self):
        return 'local' if self.drill else str(self._view)

    def remember(self):
        table=self.matrix if self._view else self.table
        dest=dict(scale=self.j.scale,query=self.search.text(),only=self.only.isChecked(),
                  issue=self.issue.currentData() or self.issue_key,criterion=self.focus_filter.currentIndex(),
                  metric=self.metric_filter.currentIndex(),lo=self.low_cut.text(),hi=self.high_cut.text())
        if table.rows.rowCount():
            dest['position']=table.position()
        else:
            dest['position']=self.locations.get(self.where(),{}).get('position',{})
        self.locations[self.where()]=dest

    def capture(self):
        self.remember()
        j=self.j
        j.only_marked=False
        j.marks=tuple(sorted(self.marked & j.active))
        j.query=self.search.text()
        j.drill=self.drill
        from joined_filter import pack
        saved=dict(j.context.get('filter_v2',{}))
        for name,bar in getattr(getattr(self,'joined',None),'bars',{}).items():
            if bar.session.applied: saved[name]=pack(bar.session.applied)
            elif not getattr(bar,'invalid_tree',None): saved.pop(name,None)
        j.context=dict(view=self._view,locations=dict(self.locations),local_seed=dict(self.local_seed))
        if saved: j.context['filter_v2']=saved
        return j.snapshot()

    def apply_location(self,state):
        def update(w,value):
            with QSignalBlocker(w):
                if hasattr(w,'setCurrentIndex'):
                    w.setCurrentIndex(value)
                elif hasattr(w,'isChecked'):
                    w.setChecked(value)
                else:
                    w.setText(value)
        self.filter_wait.stop()
        if self._view==0:
            self.j.scale=state.get('scale',3)
            update(self.scale,self.j.scale)
        update(self.search,state.get('query',''))
        update(self.only,state.get('only',False))
        self.issue_key=state.get('issue')
        update(self.issue,max(0,self.issue.findData(self.issue_key)))
        update(self.focus_filter,state.get('criterion',0))
        update(self.metric_filter,state.get('metric',0))
        update(self.low_cut,state.get('lo',''))
        update(self.high_cut,state.get('hi',''))

    def update_range(self):
        j=self.j
        self.index={}
        self.direct={}
        self.marked.intersection_update(j.active)
        aliases={}
        shops={}
        for n in j.rows:
            s,k=pair_of(j.row(n))
            if s not in shops:
                shops[s]=(s+' '+title(self.owner.stores,s)).casefold()
            if k not in aliases:
                aliases[k]=(k+' '+product(self.catalog,k)).casefold()
            self.index[n]=(s,k,shops[s]+' '+aliases[k])
            if n in j.active:
                self.direct[s,k]=None if (s,k) in self.direct else n
        self.change_filter(restore=True,save=False)

    def reset_filter(self):
        # Clear observation conditions only, including when working within a local scope.
        self.apply_location({'scale':self.j.scale})
        if hasattr(self,'joined') and self.joined.active and self.joined.active.plan:
            self.joined.active.clear()
        else:
            self.change_filter()

    def reset_range(self):
        self.drill=None
        self.local_seed={}
        self.locations={}
        self._view=0
        self.reference=self.last=self.review=None
        self.issue_sets={}
        self.issues={}
        with QSignalBlocker(self.view):
            self.view.setCurrentIndex(0)
        self.stack.setCurrentIndex(0)
        self.apply_location({'scale':self.j.scale})
        self.update_range()
        self.invalidate()

    def controls(self):
        overview=self._view in (1,2)
        grid=self._view==0
        drill=self.drill
        j=self.j
        self.simple=(len(j.rows)==1 and len(j.active)==1 and not j.source and not drill
                     and grid and not self.search.text() and not self.only.isChecked() and j.scale==3
                     and not self.focus_filter.currentIndex() and not self.metric_filter.currentIndex()
                     and not (getattr(self,'joined',None) and self.joined.active and self.joined.active.plan))
        heading='策略配置  /  '+self.local_name() if drill else '策略配置  /  '+j.kind
        self.head.setText(self.head.fontMetrics().elidedText(heading,Qt.TextElideMode.ElideRight,460))
        self.head.setToolTip(heading)
        self.view.setTabText(0,'局部配置' if drill else '全部配置')
        self.adjust.setVisible(overview)
        self.adjust.setText('调整所选门店' if self._view==1 else '调整所选商品')
        self.return_summary.setVisible(bool(drill))
        if drill:
            self.return_summary.setText('返回门店资金汇总' if drill[0]==0 else '返回商品资金汇总')
        self.return_all.setVisible(bool(drill))
        for b in (self.store_btn,self.product_btn):
            b.setVisible(grid and not j.source and not drill)
        self.period_bar.setVisible(grid and not drill and j.kind in (ADD,TEMP,ADJUST))
        for b in (self.only,self.scale,self.check_results,self.cancel_marks):
            b.setVisible(grid and not self.simple)
        for b in (self.search,self.focus_filter,self.reset_view):
            b.setVisible(not self.simple)
        self.metric_filter.setVisible(not self.simple)
        for i in (2,3):
            self.metric_filter.model().item(i).setEnabled(not overview)
        for b in (self.low_cut,self.high_cut):
            b.setVisible(not self.simple and self.metric_filter.currentIndex()>0)
        self.actions.setVisible(grid and not self.simple)
        # Keep the local edit surface local. Changing the governance list and
        # abandoning all changes are deliberate actions from the full view.
        for action in self.range_actions:
            action.setVisible(not drill)
        self.single_undo.setVisible(self.simple and j.kind not in (STOP,RESUME,CLEAR))
        self.issue.setVisible(grid and bool(self.issue_sets))
        self.bind_btn.setVisible(grid and (j.kind not in (ADD,TEMP) or bool(self.issue_sets)))
        self.numbers.setVisible(grid and j.kind not in (STOP,RESUME))
        for b in (self.lo_title,self.hi_title,self.lo,self.hi):
            b.setVisible(j.kind!=CLEAR)
        self.apply.setVisible(not self.simple and j.kind!=CLEAR)
        self.paste.setVisible(not self.simple and j.kind!=CLEAR)
        self.upper.setVisible(j.kind in (ADJUST,CLEAR) or bool(j.source))
        self.lower.setVisible(j.kind in (ADJUST,CLEAR) or bool(j.source))
        self.undo_btn.setVisible(not self.simple)
        self.undo_btn.setText('撤销局部勾选' if drill else '撤销勾选')
        if j.source:
            self.fix_bar.setVisible(grid)
        self.save_marked.setVisible(not j.source and (len(j.active)>1 or bool(self.marked)))
        self.save_marked.setToolTip('只核对当前筛选内已勾选的待改行，含其他页。' if self.mixed and grid else '只核对全局已勾选的待改行，包含其他页面和筛选隐藏的勾选。')
        self.cancel_marks.setToolTip('清空本作业所有勾选，草稿保持不变。')
        self.only.setToolTip('筛选只改变当前显示。全部保存仍包含隐藏的待改行。')

    def local_name(self):
        axis,key=self.drill
        return title(self.owner.stores,key) if axis==0 else product(self.catalog,key)

    def filters(self):
        def number(c):
            v=c.text().strip()
            if not v:
                return None
            num=Decimal(v)
            if not num.is_finite():
                raise InvalidOperation
            return num
        self.filter_error=''
        try:
            metric=self.metric_filter.currentIndex()
            lo,hi=(number(self.low_cut),number(self.high_cut)) if metric else (None,None)
            if lo is not None and hi is not None and lo>hi:
                raise InvalidOperation
        except InvalidOperation:
            self.filter_error='请输入有效区间，最小值不能大于最大值。'
            return 0,0,None,None
        return self.focus_filter.currentIndex(),metric,lo,hi

    def change_filter(self,*_,restore=False,save=True):
        self.filter_wait.stop()
        if not restore:
            self.remember()
        from joined_strategy import configure_filter
        configure_filter(self)
        self.controls()
        words=self.search.text().casefold().split()
        limits=self.filters()
        data=self.review or self.last
        filtered=bool(limits[0] or limits[1] and limits[2:]!=(None,None))
        if self._view:
            self.show_matrix(data,words,limits,restore)
        else:
            details=data['details'] if data else {}
            def match(n):
                s,k,hay=self.index[n]
                return ((not self.drill or (s,k)[self.drill[0]]==self.drill[1])
                        and (not words or all(t in hay for t in words))
                        and (not filtered or applies(details.get((s,k),{}),*limits)))
            self.allowed=(set() if self.filter_error else self.j.active.copy() if not words and not self.drill and not filtered
                          else {n for n in self.j.active if match(n)})
            self.render(restore=restore)
        self.buttons()
        if save:
            self.autosave.changed()

    def change_scale(self,i):
        self.j.scale=i
        self.locations.pop(self.where(),None)
        self.change_filter(restore=True)

    def change_issue(self,*_):
        self.issue_key=self.issue.currentData()
        self.change_filter()

    def change_view(self,index):
        if self.closed or self._view==index:
            return
        self.remember()
        self.switch_view(index)

    def switch_view(self,index):
        self.drill=None
        self.local_seed={}
        self._view=index
        with QSignalBlocker(self.view):
            self.view.setCurrentIndex(index)
        self.stack.setCurrentIndex(int(index!=0))
        self.apply_location(self.locations.get(self.where(),{}))
        self.change_filter(restore=True)

    def adjust_current(self):
        if self.matrix.currentIndex().isValid():
            self.drilldown(self.matrix.currentIndex())
        else:
            self.problem('请在资金汇总中选择要调整的行。')

    def drilldown(self,idx):
        mode=self._view-1
        if mode not in (0,1) or not idx.isValid() or idx.row()>=self.matrix.rows.rowCount():
            return
        key=self.matrix.rows.key_at(idx.row())
        ids=[n for n in self.j.active if self.index[n][mode]==key]
        if not ids:
            return self.problem('此项仅受同店策略联动影响，不在本次配置范围内。')
        self.remember()
        self.local_seed=self.j.local_baseline(ids)
        self.drill=(mode,key)
        self._view=0
        with QSignalBlocker(self.view):
            self.view.setCurrentIndex(0)
        self.stack.setCurrentIndex(0)
        self.locations.pop('local',None)
        self.apply_location({'scale':3})
        self.change_filter(restore=True)

    def return_summary_view(self):
        if self.drill:
            self.switch_view(self.drill[0]+1)

    def return_full(self):
        self.switch_view(0)

    def place(self,table,restore):
        pos=self.locations.get(self.where(),{}).get('position',{})
        if not restore:
            pos={**pos,'x':0,'y':0,'key':None,'page':1}
        table.restore(pos)
        self.refresh_id+=1
        serial=self.refresh_id
        if restore and (pos.get('x') or pos.get('y')):
            def finish():
                if serial==self.refresh_id:
                    table.horizontalScrollBar().setValue(pos.get('x',0))
                    table.verticalScrollBar().setValue(pos.get('y',0))
            QTimer.singleShot(0,self,finish)


    def show_matrix(self,data,words,limits,restore):
        if not data:
            self.matrix.show_rows(('尚无测算结果',),[],lambda k:())
        else:
            mode=self._view-1
            rows=data[('stores','skus','details')[mode]]
            def match(key):
                if self.filter_error or not applies(rows[key],*limits,summary=mode!=2):
                    return False
                if not words:
                    return True
                if mode==0:
                    name=key+' '+title(self.owner.stores,key)
                elif mode==1:
                    name=key+' '+product(self.catalog,key)
                else:
                    name=' '.join((*key,title(self.owner.stores,key[0]),product(self.catalog,key[1])))
                return all(t in name.casefold() for t in words)
            if not words and limits==(0,0,None,None) and not self.filter_error:
                keys=None
            else:
                keys=[k for k in rows if match(k)]
            from joined_strategy import summary_facts
            bar=self.joined.active
            if getattr(bar,'invalid_tree',None): keys=[]
            elif bar.plan:
                keys=bar.match(list(rows) if keys is None else keys,
                               lambda k:summary_facts(self,mode,k,rows[k]),lambda k:k)
            else:
                bar.accept(None)
            analysis_table(self.matrix,data,mode,self.owner.stores,self.catalog,visible=keys,editor=self)
            self.place(self.matrix,restore)
        self.adjust.setEnabled(bool(self.matrix.rows.rowCount()))
        self.selection()

    def render(self,*,restore=False):
        if self.closed:
            return
        mode=self.j.scale
        part=self.issue_sets.get(self.issue.currentData(),None)
        ids=self.allowed if part is None else self.allowed&part
        if self.only.isChecked():
            ids={n for n in ids if self.j.dirty(n)}
        from joined_strategy import edit_facts
        data=self.review or self.last
        details=data['details'] if data else {}
        if getattr(self.joined.active,'invalid_tree',None): ids=set()
        self.filtered=self.joined.active.match(sorted(ids),lambda n:edit_facts(self,n,details),lambda n:n)
        members=defaultdict(list)
        for n in self.filtered:
            s,k,_=self.index[n]
            key=('全部',k,s,n)[mode]
            members[key].append(n)
        self.members=dict(members)
        self.ticked={key for key,seq in members.items() if self.marked and all(i in self.marked for i in seq)}
        self.old_ticks=set(self.ticked)
        editable=(5,6) if self.j.kind not in (STOP,RESUME,CLEAR) else ()
        columns=LOCAL if self.drill else tuple(range(len(HEADERS)))
        self.table.rows.sort_value=lambda key,c:self.sort_value(key,columns[c])
        heading=[HEADERS[i] for i in columns]
        if self.drill and mode==3:
            heading[:2]=('门店','门店编码') if self.drill[0] else ('商品','商品编码')
        self.table.show_rows(heading,self.members,
                             lambda key:reorder(self.values(key),columns),self.ticked,editable,self.patch)
        # Keep logical column IDs and editable fields stable, including persisted filter definitions.
        header=self.table.horizontalHeader()
        if not self.drill and getattr(self,'_columns_for',None)!=tuple(heading):
            for target,i in enumerate((0,1,2,4,5,6,7,8,22,11,23,26,31,28)):
                header.moveSection(header.visualIndex(i),target)
        elif self.drill and getattr(self,'_columns_for',None)!=tuple(heading):
            for i in range(header.count()):
                header.moveSection(header.visualIndex(i),i)
        self._columns_for=tuple(heading)
        self.table.setColumnHidden(0,self.simple)
        if not self.drill:
            self.table.setColumnHidden(3,self.simple)
        else:
            self.table.setColumnHidden(3,False)
        self.place(self.table,restore)
        self.selection()
        self.sync_single()

    def writable(self,pair,c):
        n=self.direct.get(pair)
        return (n is not None and not self.j.source and self.j.kind in (ADD,TEMP,ADJUST)
                and not self.busy and not self.resolving and n in self.j.active
                and (self.j.kind!=ADJUST or self.j.original(n) is not None))

    def proposed(self,pair):
        if not self.writable(pair,2):
            return ('只读','只读')
        n=self.direct[pair]
        original=self.j.original(n) or {}
        row=self.j.row(n)
        return tuple(('清除' if row[s] is None else row[s]) if s in row else
                     original.get(s) if original.get(s) is not None else '未改' for s in SIDES)

    def detail_patch(self,edits):
        if not all(self.writable(k,c) for k,c,_ in edits):
            return self.problem('仅可编辑本作业内身份明确的下限和上限。')
        return self.apply_cells([((self.direct[k],),c-2,v) for k,c,v in edits])

    def delta_note(self):
        current=self.review or self.last
        old=self.reference
        if not current:
            self.delta.hide()
            return
        previous=old and old['summary']
        now=current['summary']
        info=[]
        if self.drill:
            axis,key=self.drill
            name='stores' if axis==0 else 'skus'
            here=current[name].get(key)
            if here:
                prior=old and old[name].get(key)
                info.append(('本店' if axis==0 else '本款')+' '+transition(prior,here))
                info.append(f"缺口 {here['gap'] if here['gap'] is not None else '待核'} · 待核 {here['waiting']:,} 组")
            else:
                info.append('当前对象暂无可核对的调整')
        if old:
            info.append('全局 '+transition(previous,now))
            info.append(f"涉及 {len(old['stores'])} → {len(current['stores'])} 店 · 变更 {previous['changed']:,} → {now['changed']:,} 组")
        self.delta.setVisible(bool(info))
        self.delta.update_text(('上轮参考 · ' if self.review is None else '')+'    |    '.join(info))
