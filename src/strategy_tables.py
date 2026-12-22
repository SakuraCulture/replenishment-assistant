"""Virtual rows for strategy management, editable scopes and a shared confirmation view."""
from decimal import Decimal

from PySide6.QtCore import Qt,QAbstractTableModel,QModelIndex,Signal,QSignalBlocker
from PySide6.QtGui import QKeySequence,QColor
from PySide6.QtWidgets import (QAbstractItemView,QApplication,QTableView,QVBoxLayout,QDialog,QLineEdit,
                               QComboBox,QTabWidget,QWidget,QHBoxLayout,QSpinBox,QLabel)
from configuration_ui import fit_dialog
from daily_desk import Brief,row
from table_readability import install
from ui_controls import label,button
from product_strategies import range_text,active_range,after_end
from strategy_job import ADD,ADJUST,TEMP,STOP,RESUME,describe,action,pair_of

DISPLAY=Qt.ItemDataRole.DisplayRole
EDIT=Qt.ItemDataRole.EditRole
CHECK=Qt.ItemDataRole.CheckStateRole


def edit(hint,width=150):
    x=QLineEdit()
    x.setPlaceholderText(hint)
    x.setClearButtonEnabled(True)
    x.setMinimumWidth(min(width,98))
    x.resize(width,32)
    return x


def choice(items):
    x=QComboBox()
    x.addItems(items)
    x.setMinimumContentsLength(5)
    return x


def fmt(x):
    if x is None:
        return '待核'
    if isinstance(x,Decimal):
        return format(x,'f')
    return str(x)


def title(stores,store):
    return stores.get(store,{}).get('name') or store


def product(catalog,sku):
    item=catalog.products.get(sku) if catalog else None
    return item.name if item else sku


def amount(v):
    return '待核' if v is None else f'¥{v:,.2f}'


class Rows(QAbstractTableModel):
    # A Windows accessibility query can visit every cell synchronously on the GUI
    # thread. Only the rendered slice is paged. Keys, sorting, paste and checked
    # state always span *all* matching rows.
    page_size=200
    checkedChanged=Signal()
    def __init__(self,table):
        super().__init__(table)
        self.identities=[]
        self.offset=0
        self.headers=[]
        self.ticked=set()
        self.editable=()
        self.access=lambda key:()
        self.checkable=False
        self.writable=None
        self.patch=None
        self.cache={}

    def replace(self,headers,keys,access,checked=None,editable=(),patch=None,writable=None):
        self.beginResetModel()
        self.checkable=checked is not None
        self.headers=(('勾选',) if self.checkable else ())+tuple(headers)
        self.identities=list(keys)
        self.offset=0
        self.access=access
        self.ticked=set() if checked is None else checked
        self.editable=editable
        self.writable=writable
        self.patch=patch
        self.cache.clear()
        self.endResetModel()

    def rowCount(self,parent=QModelIndex()):
        return 0 if parent.isValid() else min(self.page_size,len(self.identities)-self.offset)

    def key_at(self,row):
        return self.identities[self.offset+row]

    @property
    def pages(self):
        return max(1,(len(self.identities)+self.page_size-1)//self.page_size)

    @property
    def page(self):
        return self.offset//self.page_size+1

    def show_page(self,page):
        offset=(max(1,min(page,self.pages))-1)*self.page_size
        if offset!=self.offset:
            self.beginResetModel()
            self.offset=offset
            self.endResetModel()

    def columnCount(self,parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self,i,orient,role=DISPLAY):
        if role==DISPLAY:
            return self.headers[i] if orient==Qt.Orientation.Horizontal and i<len(self.headers) else str(self.offset+i+1)

    def values(self,key):
        if key not in self.cache:
            if len(self.cache)>750:
                self.cache.clear()
            self.cache[key]=self.access(key)
        return self.cache[key]

    def can_edit(self,key,c):
        return c in self.editable and (self.writable is None or self.writable(key,c))

    def flags(self,index):
        f=super().flags(index)
        if index.isValid():
            if self.checkable and not index.column():
                f|=Qt.ItemFlag.ItemIsUserCheckable
            if index.row()<self.rowCount() and self.can_edit(self.key_at(index.row()),index.column()-self.checkable):
                f|=Qt.ItemFlag.ItemIsEditable
        return f

    def data(self,index,role=DISPLAY):
        if not index.isValid() or index.row()>=self.rowCount():
            return
        k=self.key_at(index.row())
        c=index.column()-self.checkable
        if c<0:
            if role==CHECK:
                return Qt.CheckState.Checked if k in self.ticked else Qt.CheckState.Unchecked
            return
        if role in (DISPLAY,EDIT,Qt.ItemDataRole.ToolTipRole):
            v=self.values(k)[c]
            if role==EDIT and v in ('未改','混合值','未设置','—'):
                return ''
            return fmt(v)
        if role==Qt.ItemDataRole.BackgroundRole and self.can_edit(k,c):
            return QColor('#E6F5F1')

    def setData(self,index,value,role=EDIT):
        if not index.isValid() or index.row()>=self.rowCount():
            return False
        k=self.key_at(index.row())
        if role==CHECK and self.checkable and index.column()==0:
            if value in (Qt.CheckState.Checked,Qt.CheckState.Checked.value):
                self.ticked.add(k)
            else:
                self.ticked.discard(k)
            self.dataChanged.emit(index,index,[CHECK])
            self.checkedChanged.emit()
            return True
        if role==EDIT and self.can_edit(k,index.column()-self.checkable) and str(value).strip():
            if str(value).strip()==fmt(self.values(k)[index.column()-self.checkable]):
                return True
            return self.patch([(k,index.column()-self.checkable,str(value).strip())])
        return False

    def sort(self,column,order):
        c=column-self.checkable
        if c<0 or not self.identities:
            return
        def by(k):
            val=self.sort_value(k,c) if hasattr(self,'sort_value') else self.access(k)[c]
            if val is None or val in ('待核','—','未改','未设置'):
                # Unknown values never displace known high investments at the top of the list.
                return (-1 if order==Qt.SortOrder.DescendingOrder else 2,0)
            if c in self.editable:
                try:
                    number=Decimal(str(val))
                    return (0,number) if number.is_finite() else (1,fmt(val))
                except ArithmeticError:
                    return (1,fmt(val))
            if isinstance(val,(int,float,Decimal)):
                return (0,Decimal(str(val)))
            return (1,fmt(val))
        self.beginResetModel()
        self.identities.sort(key=by,reverse=order==Qt.SortOrder.DescendingOrder)
        self.offset=0
        self.endResetModel()


class Table(QTableView):
    def __init__(self,parent):
        super().__init__(parent)
        self.rows=Rows(self)
        self.setModel(self.rows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectItems)
        self.setWordWrap(False)
        self.setAlternatingRowColors(True)
        self.horizontalHeader().setSectionsClickable(True)
        self.horizontalHeader().sectionClicked.connect(self.order_by)
        self.joined_order = self.order
        self.desc=False
        self.last=-1
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        install(self)

    def order_by(self,c):
        if self.rows.checkable and c==0:
            return
        financial=('预计增购金额','增购金额','月销','理论缺口','缺口成本估值')
        self.order(c,not self.desc if self.last==c else self.rows.headers[c] in financial)
        self.scrollToTop()

    def order(self,c,desc):
        if not 0<=c<len(self.rows.headers):
            return
        self.desc=desc
        self.last=c
        which=Qt.SortOrder.DescendingOrder if self.desc else Qt.SortOrder.AscendingOrder
        self.rows.sort(c,which)
        self.horizontalHeader().setSortIndicator(c,which)
        self.horizontalHeader().setSortIndicatorShown(True)

    def position(self):
        return dict(column=self.last,descending=self.desc,y=self.verticalScrollBar().value(),
                    x=self.horizontalScrollBar().value(),key=self.current(),page=self.rows.page)

    def restore(self,state):
        if state.get('column',-1)>=0:
            self.order(state['column'],bool(state.get('descending')))
        else:
            self.last=-1
            self.horizontalHeader().setSortIndicatorShown(False)
        self.rows.show_page(state.get('page',1))
        key=state.get('key')
        if isinstance(key,list):
            key=tuple(key)
        window=self.rows.identities[self.rows.offset:self.rows.offset+self.rows.rowCount()]
        if key is not None and key in window:
            self.setCurrentIndex(self.rows.index(window.index(key),0))
        self.verticalScrollBar().setValue(state.get('y',0))
        self.horizontalScrollBar().setValue(state.get('x',0))

    def current(self):
        idx=self.currentIndex()
        if idx.isValid() and idx.row()<self.rows.rowCount():
            return self.rows.key_at(idx.row())

    def show_rows(self,headers,keys,access,checked=None,editable=(),patch=None,writable=None,*,widths=()):
        self.setObjectName(self.objectName() or 'strategyData')
        previous=self.rows.headers
        self.rows.replace(headers,keys,access,checked,editable,patch,writable)
        if previous!=self.rows.headers:
            self.last=-1
            self.horizontalHeader().setSortIndicatorShown(False)
            self.reading_controller.preferred_widths=widths or tuple(
                260 if h=='店品' else 185 if h in ('门店','商品','门店编码','商品编码') else
                224 if h in ('经营原因','待核原因','最后保存') else 0 for h in self.rows.headers)
            for i,h in enumerate(self.rows.headers):
                width=57 if h=='勾选' else 198 if h in ('门店','商品','店品','身份','策略名称') else (
                       285 if any(t in h for t in ('依据','待核原因','记录','生效规则','说明','经营原因','修正','变化过程')) else max(94,25+len(h)*15))
                self.setColumnWidth(i,widths[i] if widths else width)
            from PySide6.QtCore import QTimer
            heads=self.rows.headers
            def restore_widths():
                if self.rows.headers!=heads:
                    return
                for i,h in enumerate(heads):
                    width=49 if h=='勾选' else (240 if h=='店品' else 172 if h in ('门店','商品') else
                        225 if h in ('待核或修正','经营原因','待核原因','策略身份') else
                        175 if h=='商品编码' else 121 if '区间' in h else max(76,16+len(h)*14))
                    self.setColumnWidth(i,widths[i] if widths else width)
            QTimer.singleShot(0,self,restore_widths)

    def paste(self,raw=None):
        m=self.rows
        if not m.patch:
            return
        if raw is None:
            raw=QApplication.clipboard().text()
        if not self.currentIndex().isValid() or not raw:
            return self.window().problem('先点新下限或新上限的起始单元格，再粘贴。')
        edits=[]
        for dy,line in enumerate(raw.splitlines()):
            for dx,value in enumerate(line.split('\t')):
                if not value.strip():
                    continue
                y=m.offset+self.currentIndex().row()+dy
                x=self.currentIndex().column()+dx-m.checkable
                if y>=len(m.identities) or not m.can_edit(m.identities[y],x):
                    return self.window().problem('粘贴超出可编辑范围，整次未应用。')
                edits.append((m.identities[y],x,value.strip()))
        if edits:
            m.patch(edits)

    def keyPressEvent(self,event):
        if event.matches(QKeySequence.StandardKey.Paste) and self.rows.patch:
            self.paste()
            return
        if event.matches(QKeySequence.StandardKey.Copy):
            cells=sorted((i.row(),i.column(),i.data()) for i in self.selectedIndexes())
            out={}
            for r,c,v in cells:
                out.setdefault(r,[]).append(v or '')
            QApplication.clipboard().setText('\n'.join('\t'.join(line) for line in out.values()))
            return
        super().keyPressEvent(event)


class PageBar(QWidget):
    """One page selector for a table or the visible table in a tab/stack."""
    navigated=Signal()

    def __init__(self,source,hint=''):
        super().__init__(source.parentWidget())
        self.hint=hint
        self.caption=QLabel()
        self.back=button('上一页',lambda:self.go(self.number.value()-1))
        self.forward=button('下一页',lambda:self.go(self.number.value()+1))
        self.number=QSpinBox()
        self.number.setAccessibleName('跳至第几页')
        self.number.setKeyboardTracking(False)
        self.number.setAccelerated(True)
        self.number.valueChanged.connect(self.go)
        layout=QHBoxLayout(self)
        layout.setContentsMargins(0,0,0,0)
        layout.addWidget(self.caption,1)
        for w in (self.back,self.number,self.forward):
            layout.addWidget(w)
        if isinstance(source,Table):
            self.current=lambda:source
            source.rows.modelReset.connect(self.sync)
        else:
            self.current=source.currentWidget
            source.currentChanged.connect(self.sync)
            for i in range(source.count()):
                source.widget(i).rows.modelReset.connect(self.sync)
        self.sync()

    def sync(self,*_):
        table=self.current()
        if table is None:
            self.hide()
            return
        m=table.rows
        with QSignalBlocker(self.number):
            self.number.setRange(1,m.pages)
            self.number.setSuffix(f' / {m.pages} 页')
            self.number.setValue(m.page)
        self.back.setEnabled(m.page>1)
        self.forward.setEnabled(m.page<m.pages)
        self.caption.setText(f'第 {m.offset+1:,}–{m.offset+m.rowCount():,} 行，共 {len(m.identities):,} 行'+self.hint)
        self.setVisible(m.pages>1)

    def go(self,page):
        table=self.current()
        if table is None or page==table.rows.page:
            return
        x=table.horizontalScrollBar().value()
        table.rows.show_page(page)
        table.scrollToTop()
        table.horizontalScrollBar().setValue(x)
        self.navigated.emit()


SUMMARY=('预计增购金额','预计减少金额','预计净变动','涉及数','实际变更','未达下限','待核数',
         '理论缺口','缺口成本估值','已达下限','预计增加量','预计减少量','已核价缺口数','已核增购数',
         '下限目标货值','下限已估组数','上限目标货值','上限已估组数','联动未改组数',
         '原保障货值','拟保障货值','保障增值','保障减少','净保障变动','保障量变化','仍有缺口','步长或准入受限','售价待核','库存待核','精算已核','改动商品净额','联动商品净额','计价尾差')
METRICS=('cost','saving','net','count','changed','unmet','waiting','gap','gap_cost','met','increase','decrease','gap_cost_known','cost_known',
         'target','target_known','ceiling','ceiling_known','indirect','cover_before','cover_after','cover_add','cover_cut',
         'cover_value','cover_delta','missed','pack_risk','sale_unknown','stock_unknown','simulated','direct_net','linked_net','rounding')
DETAIL=('门店','商品','商品编码','原有效区间','新有效区间','可用','有效在途','库存位置','月销','理论缺口','超上限',
        '供货仓','采购价','缺口成本估值','下限售价估值','上限售价估值','原建议','新建议','增加量','减少量','增购金额',
        '减少金额','预计深度/天','箱规','出库步长','资料日期','仓资料版本','采购价依据','原始旧缺口','原保障量','下限所需量','上限可容纳','拟保障量',
        '保障量变化','保障后位置','仍差下限','基本售价','保障货值变化','在途抵扣','保障说明','资料来源','步长依据','原采购估值','拟采购估值','计价尾差','测算依据','待核原因')
FACTS=('available','transit','position','month','gap','over','wh','price','gap_cost','target','ceiling','original',
       'proposed','increase','decrease','cost','saving','depth','box','step','date','revision','why_price',
       'old_gap','old_cover','required','capacity','cover','cover_delta','projected','missed','sale','cover_value',
       'inbound','risk','source','step_basis','original_cost','proposed_cost','rounding')


def analysis_table(table,review,mode,stores,catalog,*,visible=None,editor=None):
    if mode in (0,1):
        data=review['stores' if mode==0 else 'skus']
        def line(key):
            return ((title(stores,key) if mode==0 else product(catalog,key)),key,*(data[key][m] for m in METRICS))
        table.show_rows((('门店' if mode==0 else '商品'),'编码',*SUMMARY),data if visible is None else visible,line)
    else:
        def detail(pair):
            d=review['details'][pair]
            context='同源模型对照' if 'original' in d else '仅理论测算'
            if d['indirect']:
                context+=' · 联动影响，未改规则'
            record=(title(stores,pair[0]),product(catalog,pair[1]),pair[1],range_text(*d['old']),
                    range_text(*d['new']),*(d.get(k) for k in FACTS),context,d['pending'] or '—')
            if editor is None:
                return record
            return (*record[:2],*editor.proposed(pair),record[20],record[3],record[4],record[2],*record[5:20],*record[21:])
        keys=sorted(review['details']) if visible is None else visible
        if editor is None:
            table.show_rows(DETAIL,keys,detail)
        else:
            table.show_rows((*DETAIL[:2],'拟定下限','拟定上限',DETAIL[20],DETAIL[3],DETAIL[4],DETAIL[2],
                             *DETAIL[5:20],*DETAIL[21:]),keys,detail,editable=(2,3),patch=editor.detail_patch,
                             writable=editor.writable)


def summary(review):
    a=review['summary']
    n=len(review.get('pairs',review['stores']))
    done=len(review.get('complete',()))
    if review.get('phase')=='rules':
        return f'仅核对规则 · {n} 店尚未精算 · 库存和金额待核'
    if not a['increase_known']:
        return (f"保障货值 {amount(a['cover_before'])} → {amount(a['cover_after'])} · 增 {amount(a['cover_add'])} "
                f"减 {amount(a['cover_cut'])} · 净额 {amount(a['cover_value'])} · 受限 {a['pack_risk']:,} 组"
                f" · 库存待核 {a['stock_unknown']:,} · 售价待核 {a['sale_unknown']:,} · 未精算 {n} 店")
    scope=(f"完整 {done}/{n} 店 · 采购估值 {amount(a['purchase_before'])} → {amount(a['purchase_after'])} · "
           if a.get('purchase_before') is not None else f'已精算 {done}/{n} 店 · ')
    note='已知部分 ' if done<n else ''
    linked=f"含 {a['indirect']:,} 组联动 · " if a['indirect'] else ''
    return (linked+scope+note+f"增 {amount(a['cost'])} · 减 {amount(a['saving'])} · 净额 {amount(a['net'])} · 未完整 {n-done} 店")


def breakdown(review):
    a=review['summary']
    if not a.get('increase_known'):
        return ''
    tail=f" · 逐行两侧先取分，尾差 {amount(a['rounding'])}" if a.get('rounding') else ''
    return (f"改动商品净额 {amount(a['direct_net'])} · 其他商品联动 {amount(a['linked_net'])} · "
            f"已核采购价 {a['cost_known']:,}/{a['count']:,} 组"+tail)


def disclosure(review):
    a=review['summary']
    if review.get('phase')=='rules':
        return '尚未完成库存测算，仅保存经营目标。后续测算不补写这次回执。'
    return (f"今日保障按基本售价，已估 {a['cover_value_known']} 组 · 原始缺口按采购价 {amount(a['gap_cost'])} · "
            f"受限 {a['pack_risk']} 组 · 缺库存 {a['stock_unknown']} 组 · 缺售价 {a['sale_unknown']} 组 · "
            f"缺采购价 {a['cost_unknown']} 组。未知不计 0，未校验实际仓可供。")


class Confirmation(QDialog):
    def __init__(self,parent,job,review):
        super().__init__(parent)
        self.setObjectName('productStrategyPreview')
        self.setWindowTitle('确认商品经营策略变更')
        v=QVBoxLayout(self)
        changes=review['proposal']['changes']
        pairs={(c['values']['store'],c['values']['sku']) for c in changes}
        def op(c):
            if 'adjustment' in review:return '修改' if c['before'] else '确认新增'
            if c['line'] in review.get('operations',{}):
                return review['operations'][c['line']]
            p=c['before']
            if not p:
                return '临时新增' if job.kind==TEMP else '新增'
            if c['values']['enabled']!=p['enabled']:
                return '恢复' if c['values']['enabled'] else '停用'
            return '清除限制' if job.kind=='清除限制' else '调整'
        from collections import Counter
        counts=review.get('operation_counts') or Counter(map(op,changes))
        if 'adjustment' in review:
            counts=Counter('修改' if c['before'] else '新增' for c in changes)
            counts['跳过']=len(review['adjustment']['skipped'])
            if not changes:v.addWidget(Brief('只结束跳过项并保留原因，无正式策略写入。'))
            if any(c['before'] and c['values']['minimum'] is None and c['values']['maximum'] is None for c in changes):
                v.addWidget(Brief('本次含清除两侧限制，确认后对应原规则不再提供库存限制。请核对差异。'))
        elif review.get('operations'):v.addWidget(Brief('办理方式  '+job.intent+'    仅下方变更记录写入，跳过和无变化不增版。'))
        v.addWidget(label(f"确认变更   {len(set(s for s,k in pairs))} 家门店 · {len(set(k for s,k in pairs))} 款商品 · {len(pairs):,} 组",
                          'consoleHeading'))
        v.addWidget(Brief('    '.join(f'{k} {a:,}' for k,a in counts.items())+'     经办人 '+job.operator+'     核对日 '+job.day))
        v.addWidget(Brief(review.get('scope_note','全部待改')+
            f"  ·  实写 {len(changes):,} 条版本  ·  本次不变 {len(review['keys'])-len(changes):,} 条  ·  回执 {review['token'][:10]}"))
        v.addWidget(Brief(summary(review)))
        v.addWidget(Brief(disclosure(review)))
        if review.get('coverage'):
            from strategy_sources_ui import brief
            v.addWidget(Brief(brief(review)+' · 历史参考不计入今日'))
        if breakdown(review):
            v.addWidget(Brief(breakdown(review)))
        future_count=sum(1 for c in changes if c['values']['start']>job.day)
        if future_count:
            v.addWidget(Brief(f'{future_count} 条尚未到生效日。今日数值无法代表未来采购影响。'))
        if review.get('model_errors'):
            v.addWidget(Brief(f"本次 {len(review['model_errors'])} 家精算待核，仅列已知值。可返回补算或只保存规则。"))
        tabs=QTabWidget()
        self.tabs=tabs
        v.addWidget(tabs,1)
        for name in ('配置差异','门店资金影响','商品资金影响','店品明细','生效时间','待核事项'):
            tabs.addTab(Table(self),name)
        self.pages=PageBar(tabs,'  ·  翻页与搜索不改变本次确认范围')
        v.addWidget(self.pages)
        self.find=edit('在差异中查门店或商品，不改变正式提交范围')
        v.insertWidget(v.indexOf(tabs),self.find)
        original={ (p['store'],p['sku']):p for p in review['proposal']['pairs'] }
        future={pair:list(p['existing']) for pair,p in original.items()}
        for c in changes:
            x=c['values']
            arr=future[pair_of(x)]
            if c['before']:
                arr.remove(c['before'])
            arr.append(x)

        def diff(index):
            c=changes[index]
            b=c['before'] or {}
            x=c['values']
            p=original[pair_of(x)]
            return (title(parent.owner.stores,x['store'])+' · '+x['store'],x['product'],x['sku'],op(c),
                    range_text(b.get('minimum'),b.get('maximum')),range_text(x['minimum'],x['maximum']),
                    range_text(p['before'],p['upper_before']),range_text(p['after'],p['upper_after']),
                    x['start'],x['end'] or '长期',x['reason'],len(p['overlap']),describe(c['before']),
                    '、'.join(describe(y) if 'revision' in y else y['name']+'（本次）' for y in future[pair_of(x)]
                             if y['enabled'] and y['start']<=job.day and (not y['end'] or y['end']>=job.day)) or '无',c['line'])
        tabs.widget(0).show_rows(('门店','商品','商品编码','操作','原指定区间','新指定区间','原有效区间','新有效区间','生效日',
            '截止日','经营原因','重叠数','原记录','保存后生效规则','源行'),range(len(changes)),diff)

        from joined_filter_ui import Surfaces
        from joined_fields import columns
        snapshots={}
        self.joined=Surfaces(self,v,'strategy.confirm',lambda:locate(self.find.text()))
        self.joined.at=v.indexOf(tabs)
        def locate(text):
            i=tabs.currentIndex()
            table=tabs.widget(i)
            if i not in snapshots:
                model=table.rows
                snapshots[i]=tuple(model.headers),tuple(model.identities),model.access
            headers,keys,values=snapshots[i]
            bar=self.joined.show(str(i),columns(headers),table,'仅查核对明细 · 不改变本次正式保存范围')
            if i==0 and text.strip():keys=searched(text)
            result=bar.match_cells(keys,values,lambda key:key)
            table.show_rows(headers,result,values)
            if table.last>=0:table.order(table.last,table.desc)
        def searched(text):
            words=text.strip().casefold().split()
            keys=[]
            for i,change in enumerate(changes):
                x=change['values']
                name=' '.join((title(parent.owner.stores,x['store']),x['store'],x['product'],x['sku'])).casefold()
                if all(w in name for w in words):
                    keys.append(i)
            return keys
        self.find.textChanged.connect(locate)
        tabs.currentChanged.connect(lambda i:self.find.setVisible(i==0))

        def period(i):
            from datetime import date,timedelta
            c=changes[i]
            x=c['values']
            pair=pair_of(x)
            start,end=x['start'],x['end']
            before=(date.fromisoformat(start)-timedelta(days=1)).isoformat() if start>'0001-01-01' else None
            def at(day):
                return range_text(*active_range(future[pair],day)) if day else '—'
            from product_strategies import boundaries
            points=sorted({start,*(d for d in boundaries(future[pair]) if d>start and (not end or d<=end))})
            return (title(parent.owner.stores,pair[0]),x['product'],start,end or '长期',at(before),at(start),
                    at(after_end(end)),'   '.join(d+'  '+at(d) for d in points))
        tabs.widget(4).show_rows(('门店','商品','生效日期','截止日含当日','生效前一天','生效当日','截止次日','期内变化过程'),range(len(changes)),period)
        def tab(i):
            if 1<=i<=3:
                analysis_table(tabs.widget(i),review,i-1,parent.owner.stores,parent.catalog)
            if i==5:
                rows={k:d for k,d in review['details'].items() if d['pending'] or d.get('pack_risk')}
                tabs.widget(i).show_rows(('门店','商品','待核原因','测算说明'),rows,
                    lambda k:(title(parent.owner.stores,k[0]),product(parent.catalog,k[1]),rows[k]['pending'] or rows[k].get('risk'),
                              review['model_errors'].get(k[0],'待核项不计入已知金额')))
            locate(self.find.text())
        tabs.currentChanged.connect(tab)
        tab(0)
        self.save=button('确认保存策略' if changes else '确认结束跳过项',self.accept,True)
        v.addLayout(row(label('仅修改商品经营策略，已锁定的补货作业不变，不生成订单。'),None,
                        button('返回修改',self.reject),self.save))
        fit_dialog(self,1410,745)
