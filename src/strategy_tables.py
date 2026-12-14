"""Virtual rows for strategy management, editable scopes and a shared confirmation view."""
from decimal import Decimal

from PySide6.QtCore import Qt,QAbstractTableModel,QModelIndex,Signal
from PySide6.QtGui import QKeySequence,QColor
from PySide6.QtWidgets import QAbstractItemView,QApplication,QTableView,QVBoxLayout,QDialog,QLineEdit,QComboBox,QTabWidget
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
    checkedChanged=Signal()
    def __init__(self,table):
        super().__init__(table)
        self.identities=[]
        self.headers=[]
        self.ticked=set()
        self.editable=()
        self.access=lambda key:()
        self.checkable=False
        self.patch=None
        self.cache={}

    def replace(self,headers,keys,access,checked=None,editable=(),patch=None):
        self.beginResetModel()
        self.checkable=checked is not None
        self.headers=(('勾选',) if self.checkable else ())+tuple(headers)
        self.identities=list(keys)
        self.access=access
        self.ticked=set() if checked is None else checked
        self.editable=editable
        self.patch=patch
        self.cache.clear()
        self.endResetModel()

    def rowCount(self,parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.identities)

    def columnCount(self,parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self,i,orient,role=DISPLAY):
        if role==DISPLAY:
            return self.headers[i] if orient==Qt.Orientation.Horizontal and i<len(self.headers) else str(i+1)

    def values(self,key):
        if key not in self.cache:
            if len(self.cache)>750:
                self.cache.clear()
            self.cache[key]=self.access(key)
        return self.cache[key]

    def flags(self,index):
        f=super().flags(index)
        if index.isValid():
            if self.checkable and not index.column():
                f|=Qt.ItemFlag.ItemIsUserCheckable
            if index.column()-self.checkable in self.editable:
                f|=Qt.ItemFlag.ItemIsEditable
        return f

    def data(self,index,role=DISPLAY):
        if not index.isValid() or index.row()>=len(self.identities):
            return
        k=self.identities[index.row()]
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
        if role==Qt.ItemDataRole.BackgroundRole and c in self.editable:
            return QColor('#E6F5F1')

    def setData(self,index,value,role=EDIT):
        if not index.isValid():
            return False
        k=self.identities[index.row()]
        if role==CHECK and self.checkable and index.column()==0:
            if value in (Qt.CheckState.Checked,Qt.CheckState.Checked.value):
                self.ticked.add(k)
            else:
                self.ticked.discard(k)
            self.dataChanged.emit(index,index,[CHECK])
            self.checkedChanged.emit()
            return True
        if role==EDIT and index.column()-self.checkable in self.editable and str(value).strip():
            return self.patch([(k,index.column()-self.checkable,str(value).strip())])
        return False

    def sort(self,column,order):
        c=column-self.checkable
        if c<0 or not self.identities:
            return
        def by(k):
            val=self.sort_value(k,c) if hasattr(self,'sort_value') else self.access(k)[c]
            if c in self.editable:
                try:
                    return (0,Decimal(str(val)))
                except ArithmeticError:
                    return (1,fmt(val))
            if isinstance(val,(int,float,Decimal)):
                return (0,Decimal(str(val)))
            return (1,fmt(val))
        self.beginResetModel()
        self.identities.sort(key=by,reverse=order==Qt.SortOrder.DescendingOrder)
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
        self.desc=False
        self.last=-1
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        install(self)

    def order_by(self,c):
        self.desc=not self.desc if self.last==c else False
        self.last=c
        self.rows.sort(c,Qt.SortOrder.DescendingOrder if self.desc else Qt.SortOrder.AscendingOrder)

    def current(self):
        idx=self.currentIndex()
        if idx.isValid() and idx.row()<self.rows.rowCount():
            return self.rows.identities[idx.row()]

    def show_rows(self,headers,keys,access,checked=None,editable=(),patch=None):
        self.setObjectName(self.objectName() or 'strategyData')
        previous=self.rows.headers
        self.rows.replace(headers,keys,access,checked,editable,patch)
        if previous!=self.rows.headers:
            for i,h in enumerate(self.rows.headers):
                width=57 if h=='勾选' else 198 if h in ('门店','商品','店品','身份','策略名称') else (
                       285 if any(t in h for t in ('依据','待核原因','记录','生效规则','说明','经营原因','修正','变化过程')) else max(94,25+len(h)*15))
                self.setColumnWidth(i,width)
            from PySide6.QtCore import QTimer
            heads=self.rows.headers
            def restore_widths():
                if self.rows.headers!=heads:
                    return
                for i,h in enumerate(heads):
                    width=49 if h=='勾选' else (240 if h=='店品' else 172 if h in ('门店','商品') else
                        225 if h in ('待核或修正','经营原因','待核原因','策略身份') else
                        175 if h=='商品编码' else 121 if '区间' in h else max(76,16+len(h)*14))
                    self.setColumnWidth(i,width)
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
                y=self.currentIndex().row()+dy
                x=self.currentIndex().column()+dx-m.checkable
                if y>=len(m.identities) or x not in m.editable:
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


SUMMARY=('涉及数','实际变更','已达下限','未达下限','理论缺口','缺口成本估值','预计增加量','预计减少量',
         '预计增购金额','预计减少金额','预计净变动','待核数','已核价缺口数','已核增购数')
METRICS=('count','changed','met','unmet','gap','gap_cost','increase','decrease','cost','saving','net','waiting','gap_cost_known','cost_known')
DETAIL=('门店','商品','商品编码','原有效区间','新有效区间','可用','有效在途','库存位置','月销','理论缺口','超上限',
        '供货仓','采购价','缺口成本估值','下限售价估值','上限售价估值','原建议','新建议','增加量','减少量','增购金额',
        '减少金额','预计深度/天','箱规','出库步长','资料日期','仓资料版本','采购价依据','测算依据','待核原因')
FACTS=('available','transit','position','month','gap','over','wh','price','gap_cost','target','ceiling','original',
       'proposed','increase','decrease','cost','saving','depth','box','step','date','revision','why_price')


def analysis_table(table,review,mode,stores,catalog):
    if mode in (0,1):
        data=review['stores' if mode==0 else 'skus']
        def line(key):
            return ((title(stores,key) if mode==0 else product(catalog,key)),key,*(data[key][m] for m in METRICS))
        table.show_rows((('门店' if mode==0 else '商品'),'编码',*SUMMARY),data,line)
    else:
        def detail(pair):
            d=review['details'][pair]
            context='同源模型对照' if 'original' in d else '仅理论测算'
            if d['indirect']:
                context+=' · 联动影响，未改规则'
            return (title(stores,pair[0]),product(catalog,pair[1]),pair[1],range_text(*d['old']),
                    range_text(*d['new']),*(d.get(k) for k in FACTS),context,d['pending'] or '—')
        table.show_rows(DETAIL,sorted(review['details']),detail)


def summary(review):
    a=review['summary']
    top=max((t['cost'] for t in review['stores'].values() if t['cost'] is not None),default=None)
    return (f"缺口成本估值 {amount(a['gap_cost'])}   预计增购 {amount(a['cost'])}   预计减少 {amount(a['saving'])}   "
            f"单店最高增购 {amount(top)}   已核增购 {a['cost_known']}/{a['count']}   待核 {a['waiting']}")


class Confirmation(QDialog):
    def __init__(self,parent,job,review):
        super().__init__(parent)
        self.setObjectName('productStrategyPreview')
        self.setWindowTitle('确认商品经营策略变更')
        v=QVBoxLayout(self)
        changes=review['proposal']['changes']
        pairs={(c['values']['store'],c['values']['sku']) for c in changes}
        def op(c):
            p=c['before']
            if not p:
                return '临时新增' if job.kind==TEMP else '新增'
            if c['values']['enabled']!=p['enabled']:
                return '恢复' if c['values']['enabled'] else '停用'
            return '清除限制' if job.kind=='清除限制' else '调整'
        from collections import Counter
        counts=Counter(map(op,changes))
        v.addWidget(label(f"确认变更   {len(set(s for s,k in pairs))} 家门店 · {len(set(k for s,k in pairs))} 款商品 · {len(pairs):,} 组",
                          'consoleHeading'))
        v.addWidget(Brief('    '.join(f'{k} {a:,}' for k,a in counts.items())+'     经办人 '+job.operator+'     核对日 '+job.day))
        v.addWidget(Brief(summary(review)))
        v.addWidget(Brief('汇总只计已核值，未知项不计作 0。理论缺口按采购成本估值，目标货值按基本售价估值。'))
        tabs=QTabWidget()
        self.tabs=tabs
        v.addWidget(tabs,1)
        for name in ('配置差异','门店资金影响','商品资金影响','店品明细','生效时间','待核事项'):
            tabs.addTab(Table(self),name)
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
            return (title(parent.owner.stores,x['store']),x['product'],x['sku'],op(c),
                    range_text(b.get('minimum'),b.get('maximum')),range_text(x['minimum'],x['maximum']),
                    range_text(p['before'],p['upper_before']),range_text(p['after'],p['upper_after']),
                    x['start'],x['end'] or '长期',x['reason'],len(p['overlap']),describe(c['before']),
                    '、'.join(describe(y) if 'revision' in y else y['name']+'（本次）' for y in future[pair_of(x)]
                             if y['enabled'] and y['start']<=job.day and (not y['end'] or y['end']>=job.day)) or '无',c['line'])
        tabs.widget(0).show_rows(('门店','商品','商品编码','操作','原指定区间','新指定区间','原有效区间','新有效区间','生效日',
            '截止日','经营原因','重叠数','原记录','保存后生效规则','源行'),range(len(changes)),diff)

        def locate(text):
            words=text.strip().casefold().split()
            keys=[]
            for i,change in enumerate(changes):
                x=change['values']
                name=' '.join((title(parent.owner.stores,x['store']),x['store'],x['product'],x['sku'])).casefold()
                if all(w in name for w in words):
                    keys.append(i)
            grid=tabs.widget(0)
            grid.show_rows(grid.rows.headers,keys,diff)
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
                rows={k:d for k,d in review['details'].items() if d['pending']}
                tabs.widget(i).show_rows(('门店','商品','待核原因','测算说明'),rows,
                    lambda k:(title(parent.owner.stores,k[0]),product(parent.catalog,k[1]),rows[k]['pending'],
                              review['model_errors'].get(k[0],'待核项不计入已知金额')))
        tabs.currentChanged.connect(tab)
        self.save=button('确认保存策略',self.accept,True)
        v.addLayout(row(label('仅修改商品经营策略，已锁定的补货作业不变，不生成订单。'),None,
                        button('返回修改',self.reject),self.save))
        fit_dialog(self,1410,745)
