"""Daily plans contain store/SKU targets only. Allocation belongs to daily orders."""
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal

from PySide6.QtCore import QAbstractTableModel, QDateTime, QModelIndex, QSignalBlocker, Qt
from PySide6.QtWidgets import (QAbstractItemView, QDateTimeEdit, QHBoxLayout, QLabel, QLineEdit,
    QStyledItemDelegate, QTableView, QTabWidget, QVBoxLayout, QWidget)

import special_plans as plans
from jst_allocation import number, text
from policy_editor_ui import Picker, PolicyEditor, alert, choice, named
from store_consumables import REASON as CONSUMABLE_REASON
from ui_controls import button

R = Qt.ItemDataRole
F = Qt.ItemFlag
CHECKED = Qt.CheckState.Checked
KINDS = tuple(plans.LINE_KINDS)
HELP = ('新增数量允许日常抵扣。持有下限按可用库存和全部在途核对缺口。'
        '只有「额外新增」在日常之外另补。')


class TypeDelegate(QStyledItemDelegate):
    values = KINDS

    def createEditor(self, parent, option, index):
        combo = choice(self.values)
        combo.setParent(parent)
        combo.activated.connect(lambda _: self.commitData.emit(combo))
        return combo

    def setEditorData(self, editor, index):
        editor.setCurrentText(index.data(R.EditRole))

    def setModelData(self, editor, model, index):
        model.setData(index, editor.currentText(), R.EditRole)


class WarehouseDelegate(TypeDelegate):
    values = ('随日常', *plans.WAREHOUSES)


def editable(table, column):
    table.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked |
                          QAbstractItemView.EditTrigger.EditKeyPressed |
                          QAbstractItemView.EditTrigger.AnyKeyPressed)
    table.setItemDelegateForColumn(column, TypeDelegate(table))


class ProductPicker(Picker):
    """Keep defaults by SKU across pages and filters, independent of overrides."""
    def __init__(self, name, columns):
        super().__init__(name, ('商品名称','商品编码','目标类型','每店默认数量',*columns[2:-1]))
        self.defaults = {}
        editable(self.table, 3)

    def set_rows(self, rows):
        super().set_rows((sku, (*cells[:2], '', '', *cells[2:-1])) for sku,cells in rows)

    def draw(self):
        super().draw()
        with QSignalBlocker(self.table):
            for i,sku in enumerate(self.page_keys()):
                goal,qty = self.defaults.get(sku,(KINDS[0],''))
                for j in range(self.table.columnCount()):
                    cell = self.table.item(i,j)
                    if j in (3,4):
                        cell.setText(goal if j==3 else qty)
                        cell.setToolTip('双击修改。'+HELP if j==3 else '每家所选门店各用此数量。')
                    else:
                        cell.setFlags(cell.flags() & ~F.ItemIsEditable)

    def changed(self, item):
        if item.column() not in (3,4):
            super().changed(item)
            return
        i = item.row()
        tick = self.table.item(i,0)
        qty = self.table.item(i,4).text()
        self.defaults[tick.data(R.UserRole)] = (self.table.item(i,3).text(), qty)
        if qty.strip():
            tick.setCheckState(CHECKED)

    def import_defaults(self, rows):
        for row in rows:
            sku = row['sku']
            goal,qty = self.defaults.get(sku,(KINDS[0],''))
            self.defaults[sku] = (row.get('goal_type',goal),row.get('target',qty))


class PlanTable(QAbstractTableModel):
    """Show only visible cells, even for a large store x product selection."""
    def __init__(self, headers, parent, edit=None):
        super().__init__(parent)
        self.headers,self.rows,self.edit = headers,[],edit

    def reset(self, rows):
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def columnCount(self, parent=QModelIndex()):
        return len(self.headers)

    def rowCount(self, parent=QModelIndex()):
        return len(self.rows)

    def headerData(self, section, orientation, role=R.DisplayRole):
        if role==R.DisplayRole:
            return self.headers[section] if orientation==Qt.Orientation.Horizontal else section+1

    def flags(self,index):
        flags=super().flags(index)
        if self.edit and index.isValid():
            if index.column()==0:return flags | F.ItemIsUserCheckable
            if index.column() in (3,4,5):return flags | F.ItemIsEditable
        return flags

    def data(self,index,role=R.DisplayRole):
        if not index.isValid():return None
        value=self.rows[index.row()][index.column()]
        if self.edit and index.column()==0:
            if role==R.CheckStateRole:return CHECKED if value else Qt.CheckState.Unchecked
        elif role in (R.DisplayRole,R.EditRole,R.ToolTipRole):
            return value

    def setData(self,index,value,role=R.EditRole):
        if not self.edit or not index.isValid():return False
        i,j=index.row(),index.column()
        if j==0 and role==R.CheckStateRole:
            value=value in (CHECKED,CHECKED.value)
        elif j in (3,4,5) and role==R.EditRole:
            value=str(value)
            if j==3 and value not in KINDS:return False
            if j==5 and value not in WarehouseDelegate.values:return False
        else:return False
        self.rows[i][j]=value
        self.edit(i,j,value)
        self.dataChanged.emit(index,index)
        return True


HEADERS=('门店名称 / 编码','商品名称 / SKU','目标类型','目标数量','供货仓','核对结果')


def table(title, headers, widths, edit=None):
    view=named(QTableView(),title)
    view.setModel(PlanTable(headers,view,edit))
    view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    view.setAlternatingRowColors(True)
    view.setWordWrap(False)
    view.verticalHeader().setDefaultSectionSize(max(50,view.fontMetrics().height()*2+14))
    for i,width in enumerate(widths):view.setColumnWidth(i,width)
    view.horizontalHeader().setStretchLastSection(True)
    if edit:
        editable(view,3)
        view.setItemDelegateForColumn(5,WarehouseDelegate(view))
    return view


def caption(row,key,code):
    return (row.get(key) or '名称待核')+'\n'+row[code]


def cells(row,status):
    wh='随日常' if row.get('auto_warehouse') else row.get('warehouse','待核')
    return [caption(row,'store_name','store'),caption(row,'name','sku'),row['goal_type'],
            row['target'],wh,status]


class DailyPlanEditor(PolicyEditor):
    STEPS=('选品填量','选门店','逐店计划','核对发布')
    PRODUCT_PICKER=ProductPicker
    plan_in_background = False

    def import_mode(self):
        return plans.LINE_PLAN

    def make_pages(self):
        self.make_products()
        self.make_stores()
        layout=self.pages.widget(0).layout()
        top=QHBoxLayout()
        self.name=named(QLineEdit(),'政策名称')
        top.addWidget(QLabel('政策名称'))
        top.addWidget(self.name,1)
        now=datetime.now(plans.BEIJING).replace(tzinfo=None,microsecond=0)
        self.start,self.end=QDateTimeEdit(QDateTime(now)),QDateTimeEdit(QDateTime(now+timedelta(days=7)))
        for title,date in [('北京时间开始',self.start),('截止（不含）',self.end)]:
            date.setDisplayFormat('yyyy-MM-dd HH:mm:ss')
            date.setCalendarPopup(True)
            top.addWidget(QLabel(title))
            top.addWidget(named(date,title))
        layout.insertLayout(0,top)
        hint=QLabel('双击填写每店默认数量，填量自动勾选。填 10、选两店，每店各 10。'+HELP)
        hint.setWordWrap(True)
        layout.insertWidget(1,hint)
        self.store_picker.layout().insertWidget(0,QLabel(
            '勾选的商品按每店默认数量生成计划。导入或已发布的逐店明细只给原门店，优先于默认值。'))
        self.make_plan()
        self.make_final()
        self.refresh_products()

    def make_plan(self):
        page=QWidget()
        layout=QVBoxLayout(page)
        hint=QLabel('双击类型或数量修改单行。取消勾选或填 0 即不采用。按 Ctrl 或 Shift 选中多行可批量修改。'+HELP)
        hint.setWordWrap(True)
        layout.addWidget(hint)
        actions=QHBoxLayout()
        self.bulk_type=named(choice(('保持类型',*KINDS)),'批量目标类型')
        self.bulk_qty=named(QLineEdit(),'批量目标数量')
        self.bulk_qty.setPlaceholderText('数量留空保持原值')
        for w in (self.bulk_type,self.bulk_qty,button('应用到高亮行',lambda:self.bulk()),
                  button('取消高亮行',lambda:self.bulk(False)),button('采用高亮行',lambda:self.bulk(True))):
            actions.addWidget(w)
        layout.addLayout(actions)
        self.grid, area = self.make_target_grid(page)
        layout.addWidget(area, 1)
        self.pages.addWidget(page)

    def make_target_grid(self, page):
        view = table('逐店商品计划', ('采用', *HEADERS), (64,214,268,116,100,95,148), self.remember)
        return view, view

    def plan_model(self):
        return self.grid.model()

    def focus_target(self, row):
        self.grid.setCurrentIndex(self.plan_model().index(row, 4))

    def make_final(self):
        page=QWidget()
        layout=QVBoxLayout(page)
        self.summary=QLabel()
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.summary)
        self.tabs=QTabWidget()
        self.review_grid=table('发布明细',HEADERS,(230,300,116,100,98,155))
        self.totals=table('各店目标合计',('商品名称 / SKU','目标类型','采用店数','各店目标合计'),(320,172,138,150))
        self.tabs.addTab(self.review_grid,'逐店明细')
        self.tabs.addTab(self.totals,'按商品和类型合计')
        layout.addWidget(self.tabs,1)
        self.reason=named(QLineEdit('' if self.original else '首次发布'),'发布或修订依据')
        self.reason.setPlaceholderText('请填写修订依据')
        layout.addWidget(self.reason)
        self.pages.addWidget(page)

    def load_original(self,data):
        self.name.setText(data['title'])
        for control,key in ((self.start,'start'),(self.end,'end')):
            control.setDateTime(QDateTime.fromString(data[key][:19],Qt.DateFormat.ISODate))
        for row in data['lines']:
            self.details[row['store'],row['sku']]=dict(row)
            self.catalog.stores.setdefault(row['store'],{'name':row.get('store_name','')})
        self.refresh_stores()
        self.store_picker.select(data['stores'])
        self.detail_summary.setText(f'保留原有 {len(self.details)} 条逐店明细。可直接下一步修订，或勾选新商品。')

    def show_step(self,index):
        self.pages.setCurrentIndex(index)
        self.heading.setText(f'第 {index+1} 步 · {self.STEPS[index]}')
        self.back.setEnabled(index>0)
        self.forward.setText(('下一步','生成逐店计划','核对发布','确认发布')[index])
        self.error.clear()
        (self.name,self.store_picker.search,self.grid,self.review_grid)[index].setFocus()

    def forward_step(self):
        step=self.pages.currentIndex()
        try:
            if step==0:
                plans.required(self.name.text(),'政策名称')
                if self.start.dateTime()>=self.end.dateTime():raise ValueError('截止须晚于开始')
                if not self.product_picker.checked and not self.details:
                    raise ValueError('请勾选商品并填量，或导入门店执行明细')
                for sku in self.product_picker.checked:
                    _,qty=self.product_picker.defaults.get(sku,(KINDS[0],''))
                    number(qty,sku+' 每店默认数量')
            elif step==1:
                self.generate()
            elif step==2:
                self.prepare_review()
            else:
                plans.required(self.reason.text(),'发布或修订依据')
                self.value=self.draft
                self.accept()
                return
            self.show_step(step+1)
        except (ValueError,OSError) as exc:
            alert(self.error,str(exc))

    def generate(self):
        stores=self.store_picker.checked
        if not stores:raise ValueError('请勾选门店')
        if self.plan_in_background or len(stores)*len(self.product_picker.checked)+len(self.details)>2000:
            from business_ui import run
            self.review_rows,display=run(self,self.generate_rows,(stores,),'生成逐店计划')
        else:
            self.review_rows,display=self.generate_rows(stores)
        self.plan_model().reset(display)

    def generate_rows(self, stores, progress=lambda _:None, cancel=None):
        from runtime_support import checkpoint

        sources={}
        for store in stores:
            checkpoint(cancel)
            for sku in self.product_picker.checked:
                kind,qty=self.product_picker.defaults[sku]
                sources[store,sku]=dict(store=store,sku=sku,target=qty,goal_type=kind)
        sources.update((key,row) for key,row in self.details.items() if key[0] in stores)
        if not sources:raise ValueError('所选门店没有逐店目标，请核对门店或选品')
        missing=set(stores)-{key[0] for key in sources}
        if missing:raise ValueError('以下门店没有目标，请补选商品或取消该店勾选。'+'、'.join(sorted(missing)))
        review_rows=[]
        display=[]
        for i,(key,source) in enumerate(sources.items(),1):
            if i%256==0:
                checkpoint(cancel)
                progress(f'核对门店商品 {i:,} / {len(sources):,}')
            edits=self.line_edits.get((key,plans.LINE_PLAN),{})
            row=dict(source)
            row.update(goal_type=edits.get(3,row['goal_type']),target=edits.get(4,row['target']))
            problem=''
            if 'id' not in row:
                try:
                    if 5 in edits:
                        row['warehouse'] = None if edits[5]=='随日常' else edits[5]
                    row=self.catalog.target(row,{},daily=True)
                    row['id']=plans.uid('policy-target',*key)
                    row.setdefault('source_row',i)
                except ValueError as exc:
                    problem=str(exc)
            variants=self.catalog.products.get(key[1],{})
            item=variants.get(row.get('warehouse')) or next(iter(variants.values()),{})
            if key[1] in self.catalog.restricted:
                problem = CONSUMABLE_REASON
            row['store_name']=self.catalog.stores.get(key[0],{}).get('name') or row.get('store_name','')
            row['name']=item.get('商品名称') or row.get('name','')
            review_rows.append((key,row,problem))
            values = cells(row,problem or ('逐店明细' if key in self.details else '每店默认'))
            values[4] = edits.get(5, values[4])
            display.append([edits.get(0,True),*values])
        return review_rows,display

    def remember(self,i,j,value):
        key=self.review_rows[i][0]
        self.line_edits.setdefault((key,plans.LINE_PLAN),{})[j]=value

    def bulk(self,enabled=None):
        selected=self.grid.selectionModel().selectedRows()
        model=self.plan_model()
        try:
            if not selected:raise ValueError('请先高亮要修改的行')
            qty=self.bulk_qty.text().strip()
            if enabled is None:
                if not self.bulk_type.currentIndex() and not qty:raise ValueError('请选择类型或填写数量')
                if qty:number(qty,'批量数量')
            for index in selected:
                i=index.row()
                if enabled is not None:
                    model.setData(index,CHECKED if enabled else Qt.CheckState.Unchecked,R.CheckStateRole)
                else:
                    if self.bulk_type.currentIndex():model.setData(model.index(i,3),self.bulk_type.currentText())
                    if qty:model.setData(model.index(i,4),qty)
            self.error.setText(f'已修改 {len(selected)} 行')
        except ValueError as exc:alert(self.error,str(exc))

    def prepared_lines(self, issues=None):
        lines=[]
        display=[]
        model=self.plan_model()
        for i,(key,row,problem) in enumerate(self.review_rows):
            values=model.rows[i]
            if not values[0]:continue
            try:
                qty=number(values[4],'目标数量')
                if not qty:continue
                if key[1] in self.catalog.restricted:
                    raise ValueError(CONSUMABLE_REASON)
                if values[5] and (problem or values[5] != cells(row, '')[4]):
                    requested=None if values[5]=='随日常' else values[5]
                    row=self.catalog.target(dict(row,warehouse=requested),{},daily=True)
                    row.setdefault('id',plans.uid('policy-target',*key))
                    row.setdefault('source_row',i+1)
                elif problem:raise ValueError(problem)
            except ValueError as exc:
                if issues is not None:
                    issues.append((row, str(exc)))
                    continue
                self.focus_target(i)
                raise ValueError(' / '.join(key)+' · '+str(exc)) from exc
            row=dict(row,goal_type=values[3],target=text(qty))
            lines.append(row)
            display.append(cells(row,'可采用' if row['store_name'] and row['name'] else '名称待核'))
        return lines, display

    def prepare_review(self):
        lines, display=self.prepared_lines()
        totals=defaultdict(lambda:[0,Decimal(0)])
        for row in lines:
            total=totals[(row['sku'],row['goal_type'])]
            total[0]+=1
            total[1]+=Decimal(row['target'])
        if not lines and not self.original:raise ValueError('请至少采用一条数量大于 0 的目标')
        stores=len({r['store'] for r in lines})
        products={r['sku']:caption(r,'name','sku') for r in lines}
        count=len(lines)
        removed=0
        if self.original:
            active={r['id'] for r in lines}
            for old in self.original['lines']:
                if old['id'] in active:continue
                cancelled=dict(old,target='0')
                lines.append(cancelled)
                if Decimal(old['target']):
                    display.append(cells(cancelled,'本版取消'))
                    removed+=1
        self.draft=dict(kind='policy',title=self.name.text(),mode=plans.LINE_PLAN,
                        stores=list(dict.fromkeys(r['store'] for r in lines)),lines=lines,
                        execution='daily',policy_editor=True,
                        start=self.start.dateTime().toString('yyyy-MM-ddTHH:mm:ss'),
                        end=self.end.dateTime().toString('yyyy-MM-ddTHH:mm:ss'))
        if self.original:
            self.draft['execution_state'] = plans.execution_state(self.original)
        plans.normalize(self.draft)
        self.review_grid.model().reset(display)
        self.totals.model().reset([[products[sku],kind,str(n),text(q)] for (sku,kind),(n,q) in totals.items()])
        self.tabs.setCurrentIndex(0)
        self.summary.setText(f'{self.name.text()} · {self.start.text()} 至 {self.end.text()}（北京时间，截止不含）\n'
            f'采用 {stores} 家店、{len(products)} 款、{count} 条目标 · 本版取消 {removed} 条。'
            '发布不占库存。启用后每次日常作业核对，预算和仓库存先保日常。')
