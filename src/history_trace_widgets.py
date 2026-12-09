"""Virtual read-only tables and compact evidence controls."""
from decimal import Decimal

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QRectF, QSignalBlocker, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (QComboBox, QFrame, QHBoxLayout, QListWidget, QListWidgetItem, QMenu,
                               QSizePolicy, QTabWidget, QToolButton, QVBoxLayout, QWidget)

from final_list_layout import FrozenTable
from fulfillment_detail import plain
from table_readability import full_row
from ui_controls import label


STYLE = '''
QWidget#tracePane {background:#F3F6F7;}
QWidget#tracePane QPushButton {padding:4px 8px;}
QWidget#tracePane QLineEdit, QWidget#tracePane QComboBox {padding:3px 6px;}
QTabWidget#traceTabs::pane {border:0;}
QTabBar#traceTabBar::tab {background:transparent;border:0;border-bottom:2px solid transparent;color:#41636B;
                         border-radius:4px;padding:6px 12px;}
QTabBar#traceTabBar::tab:selected {background:#DDEEE9;color:#125F56;border-bottom-color:#4F998D;font-weight:650;}
QTabBar#traceTabBar::tab:hover {background:#E8F1EF;}
QPushButton#traceNode {background:#F4F7F7;border-color:#E1E9E9;padding:4px 7px;color:#4A666B;}
QPushButton#traceNode[nodeTone="done"] {background:#E1F0EB;border-color:#C6E1D7;color:#165F55;}
QPushButton#traceNode[nodeTone="wait"] {background:#FBF1DF;border-color:#E7D7B8;color:#80521A;}
QLabel#traceTitle {font-size:17pt;color:#153C43;font-weight:650;}
QLabel#traceBadge {background:#E2F0EC;border-radius:5px;color:#145A51;font-weight:600;padding:4px 8px;}
QLabel#traceValue {font-size:15pt;color:#185B54;font-weight:650;}
QFrame#traceBand {background:white;border:1px solid #D9E7E7;border-radius:7px;}
QFrame#traceFooter {background:#E7F0EE;border:1px solid #D7E5E3;border-radius:6px;}
QWidget#tracePane QHeaderView::section {padding:5px 4px;}
QListWidget#traceGroups {background:white;border:0;outline:0;}
QListWidget#traceGroups::item {padding:3px;border-radius:4px;}
QListWidget#traceGroups::item:selected {background:#DEEEE9;color:#135D55;}
'''


def tabs():
    control = QTabWidget()
    control.setObjectName('traceTabs')
    control.tabBar().setObjectName('traceTabBar')
    control.tabBar().setExpanding(False)
    control.tabBar().setDrawBase(False)
    return control


def dropdown(items, placeholder=None):
    control = QComboBox()
    for key, title in items:
        control.addItem(title, key)
    if placeholder:
        control.setToolTip(placeholder)
    return control


def tool(name, *, check=False):
    control = QToolButton()
    control.setObjectName('dailyMenu')
    control.setText(name)
    control.setCheckable(check)
    return control


def show_value(value, kind='text', missing='—'):
    if value is None or value == '':
        return missing
    if kind == 'money':
        return f'¥{value:,.2f}'
    if kind in ('number','delta'):
        d = Decimal(str(value))
        return (f'{d:+,.4f}' if kind=='delta' and d else f'{d:,.4f}').rstrip('0').rstrip('.')
    return str(value)


def value_band(names):
    panel = QFrame()
    panel.setObjectName('traceBand')
    grid = QHBoxLayout(panel)
    grid.setContentsMargins(9,6,9,6)
    fields = {}
    for name in names:
        card = QVBoxLayout()
        card.setSpacing(0)
        card.addWidget(label(name,'consoleNote'))
        number = label('—','traceValue')
        number.setWordWrap(False)
        card.addWidget(number)
        grid.addLayout(card,1)
        fields[name] = number
    return panel, fields


class RecordModel(QAbstractTableModel):
    def __init__(self, columns, parent=None, *, missing=None):
        super().__init__(parent)
        self.columns = columns
        self.missing = missing or (lambda record, key: '—')
        self.rows, self.indices = [], []
        self.search = []
        self.sort_column = -1
        self.descending = False

    def replace(self, rows):
        self.rows = rows
        self.search = [
            ' '.join(str(record.get(key) or '') for key in ('sku','name','barcode','notes')).casefold()
            for record in rows
        ]
        self.show_indices(range(len(rows)))

    def show_indices(self, rows):
        self.beginResetModel()
        self.indices = list(rows)
        self.arrange()
        self.endResetModel()

    def arrange(self):
        if self.sort_column < 0:
            return
        key, _, _, kind = self.columns[self.sort_column]
        present = [i for i in self.indices if self.rows[i].get(key) not in (None,'')]
        absent = [i for i in self.indices if self.rows[i].get(key) in (None,'')]
        def value(i):
            stored = self.rows[i][key]
            return str(stored).casefold() if kind == 'text' else stored
        present.sort(key=value,reverse=self.descending)
        self.indices = present + absent

    def sort(self, column, order=Qt.SortOrder.AscendingOrder):
        self.sort_column, self.descending = column, order == Qt.SortOrder.DescendingOrder
        self.layoutAboutToBeChanged.emit()
        old = self.persistentIndexList()
        saved = [(self.indices[i.row()],i.column()) for i in old if i.isValid()]
        self.arrange()
        if saved:
            positions = {key: i for i,key in enumerate(self.indices)}
            self.changePersistentIndexList(old,[self.index(positions[key],col) for key,col in saved])
        self.layoutChanged.emit()

    def rowCount(self,parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.indices)

    def columnCount(self,parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.columns)

    def record(self, index):
        return self.rows[self.indices[index.row()]] if index.isValid() and 0 <= index.row() < len(self.indices) else None

    def data(self,index,role=Qt.ItemDataRole.DisplayRole):
        record = self.record(index)
        if record is None:
            return None
        key, _, _, kind = self.columns[index.column()]
        if role in (Qt.ItemDataRole.DisplayRole,Qt.ItemDataRole.ToolTipRole):
            return show_value(record.get(key),kind,self.missing(record,key))
        if role==Qt.ItemDataRole.TextAlignmentRole and kind!='text':
            return Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter

    def headerData(self,section,orientation,role=Qt.ItemDataRole.DisplayRole):
        if role==Qt.ItemDataRole.DisplayRole and orientation==Qt.Orientation.Horizontal:
            return self.columns[section][1]


class RecordTable(FrozenTable):
    def __init__(self, model, prefs, save, parent):
        super().__init__(model, prefs, parent, pinned=(0,), widths=[col[2] for col in model.columns], read_only=True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding,QSizePolicy.Policy.Expanding)
        self.setMinimumWidth(160)
        self.horizontalHeader().sectionResized.connect(lambda *_: save())
        self.prefs = prefs

    def fields(self, keys):
        keys = set(keys) | {self.model().columns[0][0]}
        for i,(key, *_) in enumerate(self.model().columns):
            self.setColumnHidden(i,key not in keys)
        self.update_frozen()

    def field_menu(self, presets, key, save):
        control = tool('字段视图')
        control.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(control)
        control.setMenu(menu)
        columns = self.model().columns
        preferred = self.prefs.get('fields', list(next(iter(presets.values()))))
        self.fields(preferred)

        def change(fields):
            self.fields(fields)
            self.prefs['fields'] = list(fields)
            save()

        def populate():
            menu.clear()
            for name, fields in presets.items():
                menu.addAction(name,lambda checked=False, items=fields: change(items))
            menu.addSeparator()
            fields = menu.addMenu('显示字段')
            for n, (k, title, _, _) in enumerate(columns):
                a = fields.addAction(title)
                a.setCheckable(True)
                a.setChecked(not self.isColumnHidden(n))
                a.setEnabled(n!=0)
                def update(checked, target=k):
                    current = {c[0] for i,c in enumerate(columns) if not self.isColumnHidden(i)}
                    current.add(target) if checked else current.discard(target)
                    change(current)
                a.toggled.connect(update)
            menu.addAction('查看当前商品全部字段',lambda:full_row(self))
        menu.aboutToShow.connect(populate)
        control.setAccessibleName(key+'字段视图')
        return control


class Groups(QListWidget):
    def __init__(self, definitions):
        super().__init__()
        self.setObjectName('traceGroups')
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.definitions = definitions
        self.items = {}
        for title, entries in definitions:
            if title:
                section = QListWidgetItem(title)
                section.setFlags(Qt.ItemFlag.NoItemFlags)
                section.setForeground(QColor('#557275'))
                self.addItem(section)
            for code, name in entries:
                item = QListWidgetItem(name)
                item.setData(Qt.ItemDataRole.UserRole,code)
                self.addItem(item)
                self.items[code] = item
        self.setCurrentItem(next(iter(self.items.values())))

    def key(self):
        item = self.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else 'all'

    def choose(self,key):
        if key in self.items:
            self.setCurrentItem(self.items[key])

    def counts(self, totals):
        for _, entries in self.definitions:
            for code, name in entries:
                self.items[code].setText(f'{name}  {totals.get(code,0):,}')


class Threshold(QWidget):
    def __init__(self):
        super().__init__()
        self.setFixedHeight(24)
        self.amount = self.limit = 0
        self.hide()

    def set_values(self, observed, threshold):
        valid = observed is not None and threshold is not None and observed >= 0 and threshold >= 0
        self.setVisible(valid)
        if valid:
            self.amount, self.limit = observed, threshold
            self.setToolTip(f'周转 {observed:g} 天 · 阈值 {threshold:g} 天')
            self.setAccessibleName(self.toolTip())
            self.update()

    def paintEvent(self,event):
        p = QPainter(self);p.setRenderHint(QPainter.RenderHint.Antialiasing)
        span = max(self.amount,self.limit,1)*1.12
        width = self.width()-10
        p.setPen(Qt.PenStyle.NoPen);p.setBrush(QColor('#E0EBEA'))
        p.drawRoundedRect(QRectF(5,8,width,8),4,4)
        p.setBrush(QColor('#AD7526' if self.amount>self.limit else '#298A78'))
        p.drawRoundedRect(QRectF(5,8,width*self.amount/span,8),4,4)
        ink = QPen(QColor('#214A4A'),2,Qt.PenStyle.DashLine)
        p.setPen(ink)
        at = int(5+width*self.limit/span)
        p.drawLine(at,3,at,21)


class QuantityBars(QWidget):
    def __init__(self):
        super().__init__()
        self.values = []
        self.setMinimumHeight(116)
        self.setMaximumHeight(156)

    def set_stages(self, values):
        self.values = values
        self.setVisible(bool(values))
        self.setAccessibleName('；'.join(f'{label} {value:g}' for label,value in values))
        self.update()

    def paintEvent(self,event):
        if not self.values:
            return
        p = QPainter(self);p.setRenderHint(QPainter.RenderHint.Antialiasing)
        line = self.height()-26
        unit = (self.width()-20) / len(self.values)
        extent = max(max(v for _,v in self.values), 1)
        scale = (line-29)/extent
        bar = min(65, unit*.55)
        prior = None
        for i,(title,current) in enumerate(self.values):
            step = prior is not None and i < len(self.values)-1
            base = prior if step else 0
            px = 10+unit*(i+.5)
            a,b=sorted((current,base))
            top = line-b*scale
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor('#AA7A35' if step and current<base else '#6D9DB0' if step else '#22806D'))
            p.drawRoundedRect(QRectF(px-bar/2,top,bar,max((b-a)*scale,2)),3,3)
            if prior is not None:
                at = int(line-prior*scale)
                p.setPen(QPen(QColor('#8EAAA9'),1,Qt.PenStyle.DashLine))
                p.drawLine(int(px-unit+bar/2),at,int(px-bar/2),at)
            p.setPen(QColor('#264E52'))
            shown = current-base if step else current
            value = f'{shown:+g}' if step and shown else f'{shown:g}'
            p.drawText(QRectF(px-unit/2,top-22,unit,20),Qt.AlignmentFlag.AlignCenter,value)
            caption = p.fontMetrics().elidedText(title,Qt.TextElideMode.ElideRight,max(0,int(unit)-2))
            p.drawText(QRectF(px-unit/2,line+3,unit,20),Qt.AlignmentFlag.AlignCenter,caption)
            prior=current


def compact_layout(widget):
    widget.setObjectName('tracePane')
    box = QVBoxLayout(widget)
    box.setContentsMargins(0,0,0,0)
    box.setSpacing(6)
    return box
