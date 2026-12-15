"""One small Qt controller per logical query. Never owns a business selection."""
from __future__ import annotations

from dataclasses import replace
from datetime import date
from functools import partial
import getpass
import hashlib
import os

from PySide6.QtCore import QObject, Qt, Signal, QEvent, QTimer, QPoint, QSize
from PySide6.QtGui import QIcon, QPainter, QPen, QPixmap, QPolygon, QColor, QShortcut, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QVBoxLayout, QLabel, QLineEdit, QToolButton,
    QPushButton, QSizePolicy, QMenu, QInputDialog, QWidget, QTableView, QAbstractItemView,
)
import shiboken6
from joined_filter import (Field, Rule, Group, FilterError, Plan, Outcome, Session, walk,
                           edit, append, child_at, SCOPE)
from joined_fields import fact, columns

BAR_STYLE = """
QFrame#joinedStrip {background:#f5faf9;border:1px solid #d2e4e2;border-radius:5px}
QFrame#joinedStrip QPushButton {padding:3px 6px;border:1px solid transparent;border-radius:4px;background:white;color:#20464b;}
QFrame#joinedStrip QPushButton:hover, QFrame#joinedStrip QPushButton:focus {border:1px solid #11786a;background:#e7f4f1;}
QFrame#joinedStrip QPushButton:disabled {color:#839a9e;border-color:#e3eceb}
QFrame#joinedStrip QPushButton[active="true"] {background:#d9eeea;color:#075d55;border:1px solid #73afa6;font-weight:600}
QFrame#joinedStrip QPushButton#joinedSummary {background:transparent;border:none;text-align:left;padding:2px;}
QFrame#joinedStrip QPushButton#joinedSummary:hover {text-decoration:underline}
QFrame#joinedStrip QLabel {color:#305d60}
"""


def button(title, call, name='', tip=''):
    result=QPushButton(title)
    result.setAutoDefault(False)
    result.setDefault(False)
    result.setAccessibleName(tip or title)
    result.setObjectName(name)
    result.setToolTip(tip or title)
    result.clicked.connect(lambda _=False: call())
    return result


def active(widget, flag):
    if widget.property('active') != flag:
        widget.setProperty('active',flag)
        widget.style().unpolish(widget)
        widget.style().polish(widget)


def preference(page, version=1):
    # Use the same local UI settings directory as the host. No repository rows,
    # operator ids, credentials or checked keys are saved.
    app=QApplication.instance()
    settings=getattr(app,'reading_settings',None)
    if not isinstance(settings,dict):
        settings=getattr(app, '_filter_memory',{})
        app._filter_memory=settings
    who=hashlib.sha256((os.environ.get('USERDOMAIN','')+'\\'+getpass.getuser()).encode()).hexdigest()[:20]
    for name in ('query_views_v2',who,page,str(version)):
        if not isinstance(settings.get(name),dict): settings[name]={}
        settings=settings[name]
    if not isinstance(settings.get('views'),dict): settings['views']={}
    return settings


def funnel(state):
    pic=QPixmap(16,16)
    pic.fill(Qt.GlobalColor.transparent)
    p=QPainter(pic)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    color=QColor('#086f62' if state else '#56767d')
    p.setPen(QPen(color,1.35))
    if state: p.setBrush(color)
    p.drawPolygon(QPolygon([QPoint(x,y) for x,y in ((2,3),(14,3),(9,9),(9,12),(7,14),(7,9))]))
    if state: p.drawLine(1,15,15,15)
    p.end()
    return QIcon(pic)


class HeaderButtons(QObject):
    """Separate hit targets from sort/resize. Does not replace the existing header."""
    def __init__(self,bar,table,pairs):
        super().__init__(table)
        self.bar=bar
        self.header=table.horizontalHeader() if hasattr(table,'horizontalHeader') else table.header()
        self.pairs=pairs
        if not self.header.property('joinedInset'):
            self.header.setProperty('joinedInset',True)
            self.header.setStyleSheet(self.header.styleSheet()+'\nQHeaderView::section:horizontal{padding-left:3px;padding-right:22px;}')
        self.tools={}
        self.icons=(funnel(False),funnel(True))
        self.timer=QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.render)
        self.header.viewport().installEventFilter(self)
        self.header.geometriesChanged.connect(self.queue)
        self.header.sectionMoved.connect(self.queue)
        self.header.sectionResized.connect(self.queue)
        self.header.sortIndicatorChanged.connect(self.queue)
        table.horizontalScrollBar().valueChanged.connect(self.queue)
        self.queue()

    def eventFilter(self, obj, e):
        if e.type()==QEvent.Type.ToolTip and shiboken6.isValid(self.bar) and self.bar.isVisible():
            col=self.header.logicalIndexAt(e.pos())
            if col in self.pairs and self.pairs[col] in self.bar.by_key:
                from PySide6.QtWidgets import QToolTip
                text=self.bar.by_key[self.pairs[col]].title
                order=(' · 升序' if self.header.sortIndicatorOrder()==Qt.SortOrder.AscendingOrder else ' · 降序'
                       ) if self.header.isSortIndicatorShown() and self.header.sortIndicatorSection()==col else ''
                old=self.header.model().headerData(col,Qt.Orientation.Horizontal,Qt.ItemDataRole.ToolTipRole)
                QToolTip.showText(e.globalPos(),text+order+(' · '+str(old) if old and old!=text else ''),obj)
                return True
        if e.type() in (QEvent.Type.Resize,QEvent.Type.Show,QEvent.Type.LayoutRequest):
            self.queue()
        return False

    def queue(self,*args):
        if shiboken6.isValid(self.timer) and not self.timer.isActive(): self.timer.start(0)

    def render(self):
        h=self.header
        if not shiboken6.isValid(h) or not shiboken6.isValid(self.bar): return
        v=h.viewport()
        used=self.bar.plan.used
        if used and self.parent() is self.bar.table:
            hidden=tuple(f.key for f in self.bar.fields if f.key in used and self.bar.hidden(f))
            if hidden!=self.bar.hidden_active: self.bar.update_strip()
        for col in self.tools.keys()-self.pairs.keys():
            self.tools[col].hide()
        for col, key in self.pairs.items():
            tool=self.tools.get(col)
            if self.bar.isHidden() or key not in self.bar.by_key or col>=h.count() or h.isSectionHidden(col):
                if tool: tool.hide()
                continue
            x=h.sectionViewportPosition(col)
            width=h.sectionSize(col)
            selected=key in used
            if x+width<10 or x>v.width() or width<48:
                if tool: tool.hide()
                continue
            if tool is None:
                tool=QToolButton(v)
                tool.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                tool.setCursor(Qt.CursorShape.PointingHandCursor)
                tool.setStyleSheet('QToolButton{border:none;background:#eaf1f2;border-radius:3px;padding:0;margin:0;min-width:0;min-height:0;}'
                                   'QToolButton:hover{background:#c7e6e2;}')
                tool.clicked.connect(lambda _=False,n=col:self.bar.open_field(self.pairs[n]))
                self.tools[col]=tool
            title=self.bar.by_key[key].title
            tool.setObjectName('columnFilter_'+key)
            expressions=sum(1 for _,n in walk(self.bar.plan.tree) if isinstance(n,Rule) and n.key==key) if selected else 0
            status=f'已筛 {expressions} 项 · ' if selected else ''
            desc=f'{title} · {status}筛选此列（Alt+下）'
            tool.setAccessibleName(desc)
            tool.setToolTip(desc+('\n'+self.bar.plan.describe() if selected else ''))
            tool.setIcon(self.icons[selected])
            tool.setIconSize(QSize(15,15))
            inset=19 if h.isSortIndicatorShown() and col==h.sortIndicatorSection() and width>=86 else 3
            tool.setGeometry(x+width-18-inset,max(0,(v.height()-21)//2),18,min(v.height(),21))
            tool.show()
            tool.raise_()


class FilterBar(QFrame):
    changed=Signal()
    def __init__(self, page, fields, parent=None, *, table=None, pins=(), scopes=('row',),
                 scope_note='当前业务范围', as_of=None, version=1, deferred=False, compact=False,
                 anchor=None, choices=None, preview=None, detail=None, business=None, cancellable=False):
        super().__init__(parent)
        self.page=page
        self.fields=tuple(fields)
        self.by_key={f.key:f for f in self.fields}
        if len(self.fields)!=len(self.by_key): raise ValueError('duplicate filter fields '+page)
        self.scopes=scopes
        self.scope_note=scope_note
        self.as_of=as_of
        self.version=version
        self.deferred=deferred
        self.cancellable=cancellable
        self.table=table
        self.anchor=anchor
        self.detail=detail
        self.choices=choices
        self.preview=preview
        self.business=business or {}
        self.session=Session()
        self.plan=self.compile(self.session.applied)
        self.pref=preference(page,version)
        self.defaults=tuple(pins)
        self.panel=None
        self.previous_focus=None
        self.aux_note=''
        self.heads=[]
        self.shortcuts=[]
        self.setObjectName('joinedStrip')
        self.setAccessibleName('组合筛选 · '+scope_note)
        self.setStyleSheet(BAR_STYLE)
        self.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Maximum)
        self.setMinimumWidth(0)
        self.compact=compact
        layout=QVBoxLayout(self)
        layout.setContentsMargins(4,3,4,3)
        layout.setSpacing(2)
        self.row=QHBoxLayout()
        self.row.setSpacing(4)
        layout.addLayout(self.row)
        self.add=button('＋ 筛选',self.browse,'joinedAdd','添加筛选 · 按中文名称或别名查找字段')
        self.builder=button('组合筛选',self.open_tree,'joinedBuild','组合筛选 · 分组、排除和查看全部条件（Ctrl+Shift+F）')
        self.logic=button('全部满足',self.change_mode,'joinedLogic')
        self.views=button('视图 ▾',self.view_menu,'joinedViews','常用视图、保存条件及快捷栏设置')
        self.direct=button('',self.direct_view,'joinedDirect')
        self.count=QLabel()
        self.count.setTextFormat(Qt.TextFormat.PlainText)
        self.count.setObjectName('joinedCount')
        self.count.setMinimumWidth(0)
        self.count.setSizePolicy(QSizePolicy.Policy.Preferred,QSizePolicy.Policy.Fixed)
        self.summary=button('',self.summary_menu,'joinedSummary')
        self.summary.setMinimumWidth(0)
        self.summary.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Fixed)
        self.undo=button('撤销',self.undo_last,'joinedUndo')
        self.clear_button=button('清除',self.clear,'joinedClear','仅清除组合筛选，固定范围与勾选保留')
        self.more=button('⋯',self.view_menu,'joinedMore','更多筛选操作')
        self.quick=[]
        for control in (self.add,self.logic,self.builder,self.views,self.direct):
            self.row.addWidget(control)
        self.row.addWidget(self.count)
        self.row.addWidget(self.summary,1)
        for control in (self.undo,self.clear_button,self.more): self.row.addWidget(control)
        self.summary_line=QHBoxLayout()
        layout.addLayout(self.summary_line)
        self.reset_pins()
        if table is not None:
            self.attach(table)
        self.update_strip()

    def rule_count(self):
        return sum(isinstance(n,Rule) for _,n in walk(self.plan.tree))

    def add_to_menu(self,menu):
        if self.plan:
            option=menu.addAction(f'查看组合筛选（{self.rule_count()}）',self.open_tree)
            option.setToolTip(self.plan.describe())
            menu.addAction('仅清除组合筛选',self.clear).setEnabled(self.session.draft is None)
            menu.addSeparator()

    def compile(self,tree):
        now=self.as_of() if callable(self.as_of) else self.as_of
        if not now:
            from work_repository import today
            now=today()
        return Plan(self.fields,tree,as_of=now,scopes=self.scopes)

    def attach(self, table, pairs=None):
        if pairs is None: pairs={f.column:f.key for f in self.fields if f.column is not None}
        if pairs:
            self.heads.append(HeaderButtons(self,table,pairs))
        if table is self.table:
            for key,call in [('Ctrl+Shift+F', self.open_tree),('Alt+Down', self.current_field)]:
                shortcut=QShortcut(QKeySequence(key),table)
                shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
                shortcut.activated.connect(call)
                self.shortcuts.append(shortcut)

    def current_field(self):
        i=self.table.currentIndex().column()
        key=next((f.key for f in self.fields if f.column==i),None)
        self.open_field(key) if key else self.browse()

    def persist(self):
        try:
            import display_settings
            display_settings.save()
        except OSError:
            self.note('本机偏好暂未保存，当前会话仍可用')

    def reset_pins(self):
        for item in self.quick:
            item.hide()
            self.row.removeWidget(item)
            item.deleteLater()
        self.quick=[]
        pins=self.pref.get('pins',self.defaults)
        if not isinstance(pins,(tuple,list)): pins=self.defaults
        for key in (k for k in pins if isinstance(k,str) and k in self.by_key):
            b=button(self.by_key[key].title,partial(self.open_field,key),'quick_'+key)
            b.key=key
            b.setMaximumWidth(126)
            self.row.insertWidget(len(self.quick)+2,b)
            self.quick.append(b)
        self.update_strip()

    def set_pins(self,pins):
        self.pref['pins']=list(dict.fromkeys(pins))
        self.persist()
        self.reset_pins()

    def values(self,key):
        f=self.by_key[key]
        vals=f.choices or (self.choices(key) if self.choices else ())
        return tuple(sorted({str(x) for x in vals if x is not None and str(x).strip()},key=str.casefold))

    def note(self,text):
        self.aux_note=text
        self.update_strip()

    def showEvent(self,e):
        super().showEvent(e)
        for h in self.heads: h.queue()
        for shortcut in self.shortcuts: shortcut.setEnabled(True)

    def hideEvent(self,e):
        super().hideEvent(e)
        for h in self.heads:
            if shiboken6.isValid(h): h.queue()
        for shortcut in self.shortcuts:
            if shiboken6.isValid(shortcut): shortcut.setEnabled(False)

    def resizeEvent(self,e):
        super().resizeEvent(e)
        self.update_strip()

    def update_strip(self):
        if not hasattr(self,'quick'): return
        width=self.width()
        short=width<560
        tree=self.plan.tree
        used=self.plan.used
        busy=bool(self.session.pending)
        failed=bool(self.session.error)
        draft=self.session.draft is not None
        self.builder.setText('继续草稿' if draft else ('组合' if short else '组合筛选'))
        self.add.setText('＋筛选' if short else '＋ 添加筛选')
        self.logic.setVisible(len(tree.items)>1 or tree.mode=='or')
        self.logic.setText(('全部满足' if tree.mode=='and' else '满足任一')+(' ⇄' if width>=570 else ''))
        self.logic.setToolTip('切换最外层关系，保留所有值与勾选\n'+self.plan.describe())
        self.logic.setAccessibleName(self.logic.text())
        self.logic.setEnabled(not busy and not draft)
        self.views.setVisible(not short)
        self.more.setVisible(short)
        self.clear_button.setVisible(bool(tree) or bool(getattr(self,'invalid_tree',None)) or failed)
        self.clear_button.setEnabled(not draft)
        cancelling=self.cancellable and busy and self.plan.tree!=self.session.applied
        self.undo.setText('取消查询' if cancelling else '撤销')
        self.undo.setVisible((cancelling and width>=555) or (self.session.previous is not None and width>=650))
        self.undo.setEnabled((not busy or cancelling) and not draft)
        direct=self.pref.get('direct','')
        self.direct.setVisible(bool(direct) and width>=725)
        if direct:
            self.direct.setText(self.fontMetrics().elidedText('★ '+str(direct),Qt.TextElideMode.ElideRight,112))
            self.direct.setToolTip(str(direct))
        room=width-(635 if not direct else 755)
        for i,b in enumerate(self.quick):
            b.setText(('✓ ' if b.key in used else '')+self.by_key[b.key].title)
            active(b,b.key in used)
            room-=min(126,b.sizeHint().width())+4
            b.setVisible(room>=0 and (i<3 or self.pref.get('density')=='expanded'))
        result=self.session.result
        text=self.plan.describe() if tree else self.scope_note
        self.hidden_active=tuple(f.key for f in self.fields if f.key in used and self.hidden(f))
        if self.hidden_active:
            names='、'.join(self.by_key[k].title for k in self.hidden_active)
            text=f'隐藏列 {len(self.hidden_active)} 项（{names}） · '+text
        if self.plan.advice: text=self.plan.advice+' · '+text
        if self.aux_note: text=self.aux_note+' · '+text
        if busy: text='查询中，仍显示上次结果 · '+text
        if failed: text='条件未应用 · '+self.session.error+' · 保留上次结果，点此重试'
        if draft: text='有未应用草稿 · '+text
        self.full_summary=text
        show_count=result is not None and bool(tree)
        self.count.setVisible(show_count and (width>=450 or not self.logic.isVisible()))
        if show_count:
            counts=f'命中 {len(result.hits):,} · 待核 {len(result.pending):,}'
            self.count.setText(counts)
            self.count.setToolTip(f'{self.scope_note} · {counts} · 未命中 {result.misses:,}')
        # The editor is anchored to the bottom of this strip. Creating its first
        # draft must not insert a row under the pointer. A folded draft can
        # expand, and when reopened keeps its existing summary position.
        on_second=self.summary_line.indexOf(self.summary)>=0
        editing=self.panel is not None and shiboken6.isValid(self.panel) and not self.panel.isHidden()
        show_draft_row=draft and (not editing or on_second)
        second=bool((tree or failed or show_draft_row or self.aux_note) and
                    (width<655 or (not self.compact and self.pref.get('density')!='minimal')))
        if second != on_second:
            if second:
                self.row.removeWidget(self.summary)
                self.summary_line.addWidget(self.summary,1)
            else:
                self.summary_line.removeWidget(self.summary)
                self.row.insertWidget(self.row.indexOf(self.undo),self.summary,1)
        self.summary.setToolTip(text)
        self.summary.setAccessibleName(text)
        self.summary.setText(self.fontMetrics().elidedText(text,Qt.TextElideMode.ElideRight,
            max(18,width-24 if second else width-sum(c.sizeHint().width()+5 for c in
                (self.add,self.logic,*self.quick,self.builder,self.views,self.direct,self.count,self.undo,
                 self.clear_button,self.more) if not c.isHidden())-23)))
        self.summary.setStyleSheet('color:#9c4513;font-weight:bold' if failed else '')
        active(self.builder,bool(tree) or draft)
        for h in self.heads:
            if shiboken6.isValid(h): h.queue()

    def hidden(self,f):
        return bool(f.column is not None and self.table is not None and shiboken6.isValid(self.table)
                    and self.table.model() is not None
                    and f.column<self.table.model().columnCount() and self.table.isColumnHidden(f.column))

    def apply(self,tree):
        try: self.plan=self.compile(tree)
        except (FilterError,ValueError) as exc:
            self.note('未应用 · '+str(exc))
            return False
        self.aux_note=''
        self.invalid_tree=None
        self.session.draft=None
        ticket=self.session.issue(tree)
        self.update_strip()
        self.changed.emit()
        if not self.deferred and self.session.pending==ticket:
            self.accept(None)
        return True

    def accept(self,result):
        if not self.session.pending and self.session.result==result and not self.session.error:return
        if self.session.pending:
            self.session.resolve(self.session.pending,result)
        else:
            self.session.result=result
            if self.session.error and getattr(self,'invalid_tree',None) is None:
                self.session.error=''
                self.session.failed=None
        self.update_strip()

    def fail(self,reason):
        if self.session.pending:
            self.session.resolve(self.session.pending,error=str(reason))
        else:
            self.session.failed=self.plan.tree
            self.session.error=str(reason)
        self.plan=self.compile(self.session.applied)
        self.update_strip()

    def retry(self):
        if self.session.failed is not None:
            self.apply(self.session.failed)

    def clear(self):
        self.apply(Group())

    def undo_last(self):
        if self.session.pending:
            if self.cancellable and self.session.draft is None:
                # A new request invalidates the reader's serial. Re-read last
                # successful conditions against the current business revision.
                self.apply(self.session.applied)
            return
        if self.session.previous is not None and self.session.draft is None:
            self.apply(self.session.previous)

    def change_mode(self):
        tree=self.plan.tree
        if tree and self.session.draft is None:
            self.apply(replace(tree,mode='or' if tree.mode=='and' else 'and'))

    def match(self, items, project, key=None, *, related=False):
        if not self.plan:
            self.accept(None)
            return items
        rows=list(items) if not isinstance(items,(list,tuple)) else items
        out=self.plan.select(((key(row) if key else i,project(row)) for i,row in enumerate(rows)),
                             related=related)
        self.accept(out)
        if not key: return [rows[i] for i in out.hits]
        hit=set(out.hits)
        return [row for row in rows if key(row) in hit]

    def match_cells(self,items,cells,key=None,*,offset=0):
        return self.match(items,lambda obj: fact(self.fields,cells(obj),offset=offset,needed=self.plan.used),key)

    def toggle(self,rule):
        if self.session.draft is not None:
            self.open_tree()
            return
        tree=self.plan.tree
        found=[p for p,n in walk(tree) if isinstance(n,Rule) and n.key==rule.key]
        if found and (len(found)>1 or len(found[0])>1):
            self.open_field(rule.key)
        elif found:
            self.apply(edit(tree,found[0],None))
        else:
            self.apply(append(tree,rule,narrow=tree.exclude or tree.scope!='row' or
                              any(isinstance(n,Group) for n in tree.items)))

    def editor(self):
        from joined_filter_panel import Editor
        if self.panel is None or not shiboken6.isValid(self.panel):
            self.panel=Editor(self)
        self.panel.present()
        return self.panel

    def browse(self):
        if self.session.draft is not None:
            self.open_tree()
            return
        self.editor().browse()

    def open_tree(self):
        if self.panel is not None and shiboken6.isValid(self.panel) and self.session.draft is not None:
            self.panel.present()
        else:
            self.editor().groups()

    def open_field(self,key):
        if self.session.draft is not None:
            self.open_tree()
            return
        self.editor().locate(key)

    def summary_menu(self):
        if self.session.draft is not None:
            self.open_tree()
            return
        menu=QMenu(self)
        if self.session.error:
            menu.addAction('重试上次查询',self.retry)
            menu.addAction('恢复上次成功条件',lambda:self.apply(self.session.applied))
        menu.addAction('查看完整条件及关系',self.open_tree)
        for path,node in walk(self.plan.tree):
            if not path: continue
            text=self.plan.describe(node)
            section=menu.addMenu('.'.join(str(x+1) for x in path)+'  '+text[:55])
            section.addAction('修改',lambda _=False,p=path:self.editor().modify(p))
            section.addAction(('移除整组' if isinstance(node,Group) else '移除此项'),
                              lambda _=False,p=path:self.apply(edit(self.plan.tree,p,None)))
        if self.plan: menu.addAction('清除组合筛选',self.clear)
        self.popup(menu,self.summary)

    def popup(self,menu,control):
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose,True)
        menu.popup(control.mapToGlobal(QPoint(0,control.height())))

    def view_menu(self):
        menu=QMenu(self)
        blocked=self.session.draft is not None or self.session.pending is not None
        menu.addAction('继续编辑草稿' if self.session.draft is not None else '组合筛选',self.open_tree)
        if self.cancellable and self.session.pending and self.plan.tree!=self.session.applied:
            menu.addAction('取消查询，恢复上次条件',self.undo_last).setEnabled(self.session.draft is None)
        if self.session.error: menu.addAction('重试未成功查询',self.retry)
        if self.session.previous is not None:
            menu.addAction('撤销上次条件',self.undo_last).setEnabled(not blocked)
        menu.addSeparator()
        for name,tree in self.business.items():
            menu.addAction(name,lambda _=False,t=tree:self.apply(t)).setEnabled(not blocked)
        for name in self.pref['views']:
            menu.addAction(('★ ' if name==self.pref.get('direct') else '')+name,
                           lambda _=False,n=name:self.restore_view(n)).setEnabled(not blocked)
        menu.addAction('将当前组合另存为视图…',self.save_view).setEnabled(bool(self.plan) and not blocked)
        if self.pref['views']:
            remove=menu.addMenu('移除个人视图')
            for name in self.pref['views']:
                remove.addAction(name,lambda _=False,n=name:self.delete_view(n))
        menu.addSeparator()
        menu.addAction('整理快捷字段与列',lambda:self.editor().settings()).setEnabled(not blocked)
        for name,density in [('极简一行','minimal'),('标准两行','standard'),('展开快捷字段','expanded')]:
            act=menu.addAction(name,lambda _=False,k=density:self.density(k))
            act.setCheckable(True)
            act.setChecked(density==self.pref.get('density','standard'))
        self.popup(menu,self.more if self.views.isHidden() else self.views)

    def density(self,key):
        self.pref['density']=key
        self.persist()
        self.update_strip()

    def view_layout(self):
        # Store only public field keys. Page, revision, eligible keys and selections
        # always belong to the current visit, never to a personal shortcut.
        layout={'pins':[q.key for q in self.quick],
                'density':self.pref.get('density','standard')}
        t=self.table
        if not isinstance(t,QTableView) or not shiboken6.isValid(t) or not t.model():
            return layout
        fields={f.column:f.key for f in self.fields
                if f.column is not None and 0<=f.column<t.model().columnCount()}
        if callable(getattr(t,'joined_column_toggle',None)):
            layout['visible']={key:not t.isColumnHidden(i) for i,key in fields.items()}
        h=t.horizontalHeader()
        if (t.isSortingEnabled() or callable(getattr(t,'joined_order',None))) and h.isSortIndicatorShown():
            key=fields.get(h.sortIndicatorSection())
            if key:
                layout['sort']=[key,h.sortIndicatorOrder()==Qt.SortOrder.DescendingOrder]
        return layout

    def check_layout(self,layout):
        if layout is None:return
        if not isinstance(layout,dict):
            raise FilterError('视图布局格式不完整')
        pins=layout.get('pins')
        visible=layout.get('visible',{})
        sort=layout.get('sort')
        if (not isinstance(pins,list) or any(type(k) is not str or k not in self.by_key for k in pins)
                or len(set(pins))!=len(pins) or layout.get('density') not in ('minimal','standard','expanded')
                or not isinstance(visible,dict) or any(k not in self.by_key or type(v) is not bool
                                                       for k,v in visible.items())):
            raise FilterError('快捷字段或列布局已变更，请重新核对')
        if sort is not None and (not isinstance(sort,list) or len(sort)!=2 or
                type(sort[0]) is not str or sort[0] not in self.by_key or type(sort[1]) is not bool):
            raise FilterError('排序字段已变更，请重新核对')
        keys=set(visible)
        if sort:keys.add(sort[0])
        if not keys:return
        t=self.table
        if (not isinstance(t,QTableView) or not shiboken6.isValid(t) or not t.model()
                or any(self.by_key[k].column is None or not 0<=self.by_key[k].column<t.model().columnCount()
                       for k in keys) or (visible and not callable(getattr(t,'joined_column_toggle',None)))
                or (sort and not (t.isSortingEnabled() or callable(getattr(t,'joined_order',None))))):
            raise FilterError('当前表格无法恢复原列或排序，请核对视图')

    def restore_layout(self,layout):
        if layout is None:return
        self.pref['pins']=layout['pins'].copy()
        self.pref['density']=layout['density']
        self.reset_pins()
        t=self.table
        # Reuse the host's own immutable-column rules. Reveal columns first so
        # that an abbreviated view can never hide the only visible column.
        for k,show in sorted(layout.get('visible',{}).items(),key=lambda pair:not pair[1]):
            i=self.by_key[k].column
            if t.isColumnHidden(i)==show and (show or sum(not t.isColumnHidden(c)
                    for c in range(t.model().columnCount()))>1):
                t.joined_column_toggle(i)
        if layout.get('sort'):
            k,desc=layout['sort']
            column=self.by_key[k].column
            if callable(getattr(t,'joined_order',None)):
                t.joined_order(column,desc)
            elif t.isSortingEnabled():
                t.sortByColumn(column,Qt.SortOrder.DescendingOrder if desc else Qt.SortOrder.AscendingOrder)

    def save_view(self):
        try:
            data=self.plan.save(self.page,self.version)
            data['layout']=self.view_layout()
        except FilterError as exc:
            self.note(str(exc))
            return
        name,ok=QInputDialog.getText(self,'保存组合筛选','视图名称 · 保存组合、快捷栏及本页支持的排序和列，沿用当前范围与勾选')
        if not ok: return
        name=name.strip()
        if not name or len(name)>48 or name in self.pref['views']:
            self.note('请填写不重复的名称，最多 48 个字符')
            return
        self.pref['views'][name]=data
        self.pref['direct']=name
        self.persist()
        self.note('已保存视图 '+name)

    def direct_view(self):
        self.restore_view(self.pref.get('direct',''))

    def delete_view(self,name):
        self.pref['views'].pop(name,None)
        if self.pref.get('direct')==name: self.pref.pop('direct',None)
        self.persist()
        self.update_strip()

    def restore_view(self,name):
        if self.session.draft is not None or self.session.pending is not None:
            self.note('请先处理当前草稿或等待查询')
            return
        try:
            data=self.pref['views'].get(name)
            p=Plan.load(data,self.fields,self.page,self.version,
                        as_of=self.compile(Group()).as_of,scopes=self.scopes)
            self.check_layout(data.get('layout'))
        except (FilterError,ValueError,TypeError) as exc:
            self.note('视图未应用 · '+str(exc))
            return
        self.restore_layout(data.get('layout'))
        if self.apply(p.tree):
            self.pref['direct']=name
            self.persist()
            self.update_strip()


def bind_cells(page, parent, layout, table, titles, refresh, *, index=None, offset=0, mapping=None,
               skip=(), scope='当前清单', rows=None, extra_fields=(), extra_choices=None, **kw):
    """Bind a bar to a complete input list. The caller filters before its page slice."""
    specs=columns(titles,offset=offset,mapping=mapping,skip=skip)+tuple(extra_fields)
    other={f.key for f in extra_fields}
    def options(key):
        if key in other:return extra_choices(key) if extra_choices else ()
        if not rows: return ()
        f=next(f for f in specs if f.key==key)
        found=set()
        for cells in rows():
            value=fact((f,),cells,offset=offset).get(key)
            if value is None: continue
            if f.kind=='tags':
                from joined_filter import standard
                found.update(standard(f,value))
            else: found.add(value)
        return found
    bar=FilterBar(page,specs,parent,table=table,scope_note=scope,choices=options,**kw)
    if index is None: layout.addWidget(bar)
    else: layout.insertWidget(index,bar)
    bar.changed.connect(refresh)
    return bar


def readonly_table(page,parent,layout,table,titles,*,index=None,scope='只读明细 · 核对仍按整单',
                   base=None,skip=(),mapping=None,compact=True):
    """For non-paged, fully materialised, non-editable detail tables only.

    It never rewrites the data model or checks a row. Paged grids, exports,
    active business selection and bulk changes require a source adapter.
    """
    def row(i):
        model=table.model()
        return tuple(model.index(i,j).data() for j in range(model.columnCount()))
    def eligible():
        return (i for i in range(table.model().rowCount()) if not base or base(i))
    def apply():
        if not shiboken6.isValid(table) or not shiboken6.isValid(bar):return
        keep=set(bar.match_cells(list(eligible()),row))
        table.setUpdatesEnabled(False)
        try:
            for i in range(table.model().rowCount()):
                if table.isRowHidden(i)==(i in keep): table.setRowHidden(i,i not in keep)
            if table.currentIndex().isValid() and table.currentIndex().row() not in keep:
                table.clearSelection()
                from PySide6.QtCore import QModelIndex
                table.setCurrentIndex(QModelIndex())
        finally:
            table.setUpdatesEnabled(True)
    bar=bind_cells(page,parent,layout,table,titles,apply,index=index,scope=scope,compact=compact,
                   rows=lambda:(row(i) for i in eligible()),skip=skip,mapping=mapping)
    bar.refresh_rows=apply
    timer=QTimer(bar)
    timer.setSingleShot(True)
    timer.timeout.connect(apply)
    def sync(*_):
        # The model can emit a last reset as Qt disposes the parent dialog.
        if shiboken6.isValid(timer) and shiboken6.isValid(bar) and (bar.plan or base):
            timer.start(0)
    for signal in (table.model().modelReset,table.model().rowsInserted,table.model().rowsRemoved,
                   table.model().layoutChanged,table.model().dataChanged):
        signal.connect(sync)
    return bar


class Surfaces:
    """One query context per projection, even when two projections share a table."""
    def __init__(self, owner, layout, page, refresh):
        self.owner=owner
        self.page=page
        self.layout=layout
        self.at=layout.count()
        self.refresh=refresh
        self.active=None
        self.bars={}

    def show(self,name,fields,table,caption,*,pins=(),detail=None,choices=None,as_of=None):
        bar=self.bars.get(name)
        if bar is None:
            bar=FilterBar(self.page+'.'+name,fields,self.owner,table=table,pins=pins,compact=True,
                          scope_note=caption,detail=detail,choices=choices,as_of=as_of)
            self.bars[name]=bar
            self.layout.insertWidget(self.at,bar)
            bar.changed.connect(self.refresh)
        if bar is not self.active:
            if self.active is not None:
                for action in self.active.shortcuts: action.setEnabled(False)
                self.active.hide()
                for h in self.active.heads: h.queue()
            self.active=bar
            for action in bar.shortcuts: action.setEnabled(True)
            bar.show()
            bar.update_strip()
        return bar


def table_titles(view):
    m=view.model()
    return tuple(m.headerData(i,Qt.Orientation.Horizontal,Qt.ItemDataRole.DisplayRole) or ''
                 for i in range(m.columnCount()))


def inspect_grid(page,parent,layout,view,scope='只查明细 · 原业务范围不变',**kw):
    if 'index' not in kw:
        pos=layout.indexOf(view)
        if pos>=0: kw['index']=pos
    return readonly_table(page,parent,layout,view,table_titles(view),scope=scope,**kw)


def list_filter(page,parent,layout,view,search,*,all_words=True,callback=None,
                fields=('门店名称','门店编码'),record=None,scope='仅过滤显示 · 保留全部勾选'):
    """Full QListWidget with a set of checked items that persists across filters."""
    from unicodedata import normalize
    def normal(value):return normalize('NFKC',value).casefold()
    def apply(*_):
        query=normal(search.text())
        words=query.split() if all_words else [query]
        items=[view.item(i) for i in range(view.count())]
        keep=[i for i in range(len(items)) if all(w in normal(items[i].text()) for w in words)]
        visible=set(bar.match_cells(keep,lambda i:record(items[i])))
        for i,item in enumerate(items):
            if item.isHidden()==(i in visible): item.setHidden(i not in visible)
        if callback: callback()
    bar=FilterBar(page,columns(fields),parent,compact=True,scope_note=scope)
    layout.insertWidget(layout.indexOf(view),bar)
    bar.changed.connect(apply)
    search.textChanged.connect(apply)
    bar.refresh_rows=apply
    return bar

def business_grid(page,parent,layout,view,scope='只查明细 · 原业务范围不变',*,refresh=None,index=None,mapping=None):
    """Keep the original row indices of business_ui.GridModel for selections and exports.

    The same view can change columns on a new revision or a payment comparison.
    A different schema has a separate query, even in that case.
    """
    from hashlib import sha256
    model=view.model()
    model.query=getattr(model,'query','')
    if refresh is None:refresh=lambda:model.filter(model.query)
    surfaces=Surfaces(parent,layout,page,refresh)
    pos=layout.indexOf(view) if index is None else index
    if pos>=0: surfaces.at=pos
    def refine(rows, indices):
        headers=tuple(map(str,model.headers))
        schema=sha256('\n'.join(headers).encode()).hexdigest()[:12]
        if schema not in surfaces.bars:
            specs=columns(headers, mapping=mapping)
            def options(key):
                f=next(f for f in specs if f.key==key)
                return {str(row[f.column]) for row in model.rows if f.column<len(row) and row[f.column] is not None}
        else:
            specs,options=None,None
        bar=surfaces.show(schema,specs,view,scope,choices=options)
        return bar.match_cells(indices,rows.__getitem__)
    model.refine=refine
    refine(model.rows,model.indices)
    return surfaces


def table_subset(page,parent,layout,view,refresh,*,scope='仅办理筛选内勾选项',skip=(0,),mapping=None):
    """Intersect a QTableWidget's prior eligibility and new conditions before its own selection logic."""
    def cells(i):
        return tuple(it.text() if (it:=view.item(i,j)) else None for j in range(view.columnCount()))
    pos=layout.indexOf(view)
    bar=bind_cells(page,parent,layout,view,table_titles(view),refresh,index=pos if pos>=0 else None,
                   scope=scope,rows=lambda:(cells(i) for i in range(view.rowCount())),skip=skip,
                   mapping=mapping,compact=True)
    def subset(indices):
        keep=set(bar.match_cells(indices,cells))
        prior=view.updatesEnabled()
        if prior:view.setUpdatesEnabled(False)
        try:
            for i in range(view.rowCount()):
                if view.isRowHidden(i)==(i in keep): view.setRowHidden(i,i not in keep)
            if view.currentRow()>=0 and view.currentRow() not in keep:
                view.clearSelection()
                view.setCurrentCell(-1,-1)
        finally:
            if prior:view.setUpdatesEnabled(True)
        return len(keep)
    bar.restrict=subset
    return bar
