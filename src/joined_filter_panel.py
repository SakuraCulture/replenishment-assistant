"""In-page editor. Enter/Escape never reach a dialog's business default button."""
from __future__ import annotations

from dataclasses import replace
from functools import partial
import shiboken6
from PySide6.QtCore import Qt, QEvent, QTimer, QPoint, QSignalBlocker
from PySide6.QtGui import QShortcut,QKeySequence
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QVBoxLayout, QLabel, QLineEdit, QPlainTextEdit,
    QComboBox, QScrollArea, QWidget, QCheckBox, QListWidget, QListWidgetItem, QSizePolicy,
    QAbstractItemView, QMenu, QLayout,
)
from joined_filter import (Rule, Group, OPS, MULTI, NO_VALUES, FilterError, SCOPE, walk, edit,
                           append, child_at, clone, values_for, split_values)
from joined_fields import aliases
from joined_filter_ui import button, active

STYLE="""
QFrame#joinedEditor {background:#fbfdfd;border:1px solid #87aea9;border-radius:7px}
QFrame#joinedEditor QFrame#groupRow {background:#ebf4f3;border:1px solid #d5e7e5;border-radius:5px}
QFrame#joinedEditor QFrame#ruleRow {background:white;border:1px solid #e0eaeb;border-radius:5px}
QFrame#joinedEditor QScrollArea {border:none;background:white}
QFrame#joinedEditor QPushButton {padding:4px 7px;min-height:19px}
QFrame#joinedEditor QPushButton:focus {border:1px solid #187769}
QFrame#joinedEditor QPushButton[active="true"] {background:#d9eeea;color:#075d55;font-weight:600}
QFrame#joinedEditor QComboBox,QFrame#joinedEditor QLineEdit {padding:3px 5px;min-height:21px;}
QFrame#joinedEditor QListWidget,QFrame#joinedEditor QPlainTextEdit {background:white;border:1px solid #ccdadd;border-radius:4px;}
QFrame#joinedEditor QListWidget::item {padding:3px 2px;min-height:21px}
QFrame#joinedEditor QListWidget::item:selected {background:#dbefeb;color:#104d49}
QFrame#joinedEditor QLabel#paneHeading {font-weight:bold;font-size:11pt;color:#164942}
QFrame#joinedEditor QLabel#paneHint {color:#466b70}
QFrame#joinedEditor QLabel#paneWarning {color:#983905}
"""

def label(txt='',style='paneHint'):
    w=QLabel(txt)
    w.setTextFormat(Qt.TextFormat.PlainText)
    w.setWordWrap(True)
    w.setObjectName(style)
    w.setMinimumWidth(0)
    w.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Preferred)
    return w


def line(*controls):
    row=QHBoxLayout()
    row.setSpacing(4)
    row.setContentsMargins(0,0,0,0)
    for c in controls:
        if c is None: row.addStretch(1)
        elif isinstance(c,tuple): row.addWidget(*c)
        else: row.addWidget(c)
    return row


def combo(pairs,name):
    box=QComboBox()
    box.setObjectName(name)
    box.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    box.setMinimumContentsLength(3)
    box.setMinimumWidth(58)
    for value,text in pairs:
        box.addItem(text,value)
    return box


def index_name(path):
    return '.'.join(str(i+1) for i in path) if path else '最外层'


class Editor(QFrame):
    def __init__(self,bar):
        parent=bar.anchor or bar.parentWidget()
        super().__init__(parent)
        self.bar=bar
        self.setObjectName('joinedEditor')
        self.setStyleSheet(STYLE)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Ignored)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        root=QVBoxLayout(self)
        root.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        root.setContentsMargins(9,8,9,8)
        root.setSpacing(5)
        self.title=label('组合筛选','paneHeading')
        self.keep=QCheckBox('固定')
        self.keep.setToolTip('应用后保留编辑位置，继续核对命中')
        self.fold=button('收起',self.fold_editor,'joinedFold','收起编辑器，暂时保留未应用草稿')
        root.addLayout(line((self.title,1),self.keep,self.fold))
        self.scope=label(bar.scope_note)
        self.scope.setMaximumHeight(41)
        self.scope.setToolTip(bar.scope_note)
        root.addWidget(self.scope)
        self.area=QScrollArea()
        self.area.setWidgetResizable(True)
        self.area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        root.addWidget(self.area,1)
        self.feedback=label()
        self.feedback.setMaximumHeight(58)
        root.addWidget(self.feedback)
        self.back=button('返回组合',self.groups,'joinedBack')
        self.cancel_button=button('取消',self.cancel,'joinedCancel')
        self.apply_button=button('应用筛选',self.submit,'joinedApply')
        self.apply_button.setStyleSheet('QPushButton{background:#146e63;color:white;font-weight:600;}'
                                       'QPushButton:disabled{background:#849f9d;}')
        root.addLayout(line(self.back,None,self.cancel_button,self.apply_button))
        self.tree=bar.session.draft if bar.session.draft is not None else bar.plan.tree
        self.body=None
        self.mode=''
        self.history=[]
        self.last_focus=None
        self.stage=None
        self.timer=QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.estimate)
        self.esc=QShortcut(QKeySequence('Esc'),self)
        self.esc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.esc.activated.connect(self.cancel)
        parent.installEventFilter(self)
        bar.installEventFilter(self)
        self.hide()

    def eventFilter(self,obj,event):
        if event.type()==QEvent.Type.Resize and self.isVisible():
            self.place()
        if obj is self.bar and event.type()==QEvent.Type.Hide and self.isVisible():
            self.hide()
        return False

    def place(self):
        parent=self.parentWidget()
        rect=parent.contentsRect()
        width,height=rect.width(),rect.height()
        reserve=self.bar.mapTo(parent,QPoint(0,self.bar.height()+2)).y()
        detail=self.bar.detail
        if (detail is not None and shiboken6.isValid(detail) and detail.isVisible()
                and detail.width()>=314 and detail.height()>=315 and width>=940):
            pos=detail.mapTo(parent,QPoint(0,0))
            self.setGeometry(pos.x(),pos.y(),detail.width(),detail.height())
        elif not self.bar.compact and width>=995 and height-reserve>=398:
            w=min(404,max(350,width//3))
            self.setGeometry(rect.right()-w+1,reserve,w,height-reserve)
        else:
            if height-reserve<360 or reserve>height*.34: reserve=0
            self.setGeometry(0,max(0,reserve),width,height-max(0,reserve))
        self.keep.setVisible(width>=730 and self.width()<width)
        self.scope.setVisible(self.height()>=355)
        self.raise_()

    def present(self):
        if not self.isVisible():
            if self.bar.session.draft is None:
                self.tree=self.bar.plan.tree
                self.history=[]
                self.last_focus=QApplication.focusWidget()
            self.place()
            self.show()
            self.raise_()
            self.setFocus()

    def away(self):
        self.timer.stop()
        self.hide()
        target=self.bar.table
        if target is None or not shiboken6.isValid(target) or not target.isVisible():
            target=self.last_focus
        if target is not None and shiboken6.isValid(target) and target.isVisible():
            target.setFocus(Qt.FocusReason.OtherFocusReason)
        else:
            self.bar.add.setFocus()

    def fold_editor(self):
        self.bar.session.draft=self.tree
        self.away()
        self.bar.update_strip()

    def cancel(self):
        self.bar.session.draft=None
        self.tree=self.bar.plan.tree
        self.history=[]
        self.bar.update_strip()
        self.away()

    def page(self,mode,title,back=True):
        self.mode=mode
        self.timer.stop()
        self.title.setText(title)
        self.back.setVisible(back)
        self.apply_button.setText('应用筛选')
        self.apply_button.setVisible(mode not in ('fields','positions','settings'))
        self.comment('')
        self.body=QWidget()
        self.body.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Preferred)
        box=QVBoxLayout(self.body)
        box.setContentsMargins(3,3,3,3)
        box.setSpacing(6)
        old=self.area.takeWidget()
        if old:
            old.hide()
            old.deleteLater()
        self.area.setWidget(self.body)
        self.area.verticalScrollBar().setValue(0)
        return box

    def comment(self,text,error=False):
        self.feedback.setStyleSheet('color:#9a3d14;' if error else 'color:#346559;')
        self.feedback.setText(text)
        self.feedback.setToolTip(text)
        self.feedback.setVisible(bool(text))

    def stage_tree(self,tree):
        self.history.append(self.tree)
        self.tree=tree
        self.bar.session.draft=tree
        self.bar.update_strip()

    def candidate(self):
        if self.mode!='value': return self.tree
        op=self.op.currentData()
        if op in MULTI and self.using_list:
            values=tuple(sorted(self.chosen))
        elif op=='between':
            values=(self.entry.text().strip(),self.upper.text().strip())
        elif op in MULTI:
            values=values_for(self.spec,op,self.paste.toPlainText())
        else:
            values=values_for(self.spec,op,self.entry.text())
        item=Rule(self.spec.key,op,values)
        if self.original is not None:
            return edit(self.tree,self.original,replace(item,uid=child_at(self.tree,self.original).uid))
        if self.destination is None:
            return append(self.tree,item)
        group=child_at(self.tree,self.destination)
        return edit(self.tree,self.destination,append(group,item,narrow=False))

    def estimate(self):
        if self.mode not in ('value','groups') or not self.isVisible(): return
        try:
            p=self.bar.compile(self.candidate())
            if p.advice:
                self.comment(p.advice,True)
                return
            if self.bar.preview is not None:
                result=self.bar.preview(p)
                if result is not None:
                    self.comment(f'预计命中 {len(result.hits):,} · 待核 {len(result.pending):,} · 当前范围 {result.total:,}')
                    return
            self.comment(('待应用 · ' if p.tree!=self.bar.plan.tree else '当前生效 · ')+p.describe()[:108])
        except (FilterError,ValueError) as exc:
            self.comment(str(exc),True)

    def submit(self,only_stage=False):
        if self.mode not in ('groups','value'): return
        try:
            tree=self.candidate()
            p=self.bar.compile(tree)
        except (FilterError,ValueError) as exc:
            self.comment(str(exc),True)
            return
        if only_stage:
            self.stage_tree(tree)
            self.groups()
            return
        if self.bar.apply(p.tree):
            if self.keep.isVisible() and self.keep.isChecked():
                self.tree=p.tree
                self.history=[]
                self.groups()
            else:
                self.away()

    def locate(self,key):
        found=[p for p,n in walk(self.tree) if isinstance(n,Rule) and n.key==key]
        if len(found)<2:
            self.value(key,found[0] if found else None)
            return
        box=self.page('positions','选择条件位置')
        box.addWidget(label('这个字段已在多个分组使用，请选择要修改的位置。'))
        for path in found:
            n=child_at(self.tree,path)
            box.addWidget(button('第 '+index_name(path)+' 项 · '+self.bar.compile(Group((n,))).describe()[:30],
                                  partial(self.value,key,path)))
        box.addWidget(button('在整个结果中再筛',partial(self.value,key)))
        box.addStretch()

    def browse(self,destination=None):
        box=self.page('fields','添加筛选')
        search=QLineEdit()
        search.setPlaceholderText('搜索字段 · 如货号、现货、天数')
        search.setClearButtonEnabled(True)
        search.setObjectName('joinedFieldSearch')
        box.addWidget(search)
        listing=QListWidget()
        listing.setObjectName('joinedFields')
        listing.setMinimumHeight(94)
        listing.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        box.addWidget(listing,1)
        empty=label('没有匹配字段，请改词或清空搜索')
        box.addWidget(empty)
        pins=[b.key for b in self.bar.quick]
        for f in sorted(self.bar.fields,key=lambda f: f.key not in pins):
            state='  · 已筛' if f.key in self.bar.plan.used else ''
            if self.bar.hidden(f): state+=' · 隐藏列'
            item=QListWidgetItem(('★ ' if f.key in pins else '　 ')+f.title+state)
            item.setData(Qt.ItemDataRole.UserRole,f.key)
            item.setToolTip(aliases(f))
            listing.addItem(item)
        def find(text):
            for i in range(listing.count()):
                it=listing.item(i)
                it.setHidden(text.casefold() not in it.toolTip().casefold())
            found=next((i for i in range(listing.count()) if not listing.item(i).isHidden()),-1)
            listing.setCurrentRow(found)
            empty.setVisible(found<0)
        def select(item):
            if self.mode!='fields' or not item or item.isHidden(): return
            key=item.data(Qt.ItemDataRole.UserRole)
            if destination is None: self.locate(key)
            else: self.value(key,None,destination)
        search.textChanged.connect(find)
        listing.itemClicked.connect(select)
        listing.itemActivated.connect(select)
        search.returnPressed.connect(lambda:select(listing.currentItem()))
        box.addLayout(line(button('快捷字段与列',self.settings),None,button('转到组合',self.groups)))
        find('')
        search.setFocus()

    def value(self,key,original=None,destination=None):
        self.spec=f=self.bar.by_key[key]
        self.original=original
        self.destination=destination
        old=child_at(self.tree,original) if original is not None else None
        box=self.page('value',f.title+(' · '+f.unit if f.unit else ''))
        pos='修改第 '+index_name(original)+' 项' if old else (
            '在整个结果中进一步筛选' if destination is None else '添加到 '+index_name(destination)+' 组')
        box.addWidget(label(pos+(' · '+f.hint if f.hint else '')))
        self.op=combo([(k,f.label(k)) for k in f.ops],'joinedOperator')
        box.addWidget(self.op)
        if old: self.op.setCurrentIndex(self.op.findData(old.op))
        self.entry=QLineEdit()
        self.entry.setObjectName('joinedValue')
        self.upper=QLineEdit()
        self.upper.setObjectName('joinedUpper')
        self.paste=QPlainTextEdit()
        self.paste.setObjectName('joinedPaste')
        self.paste.setMinimumHeight(65)
        self.paste.setMaximumHeight(148)
        self.paste.setPlaceholderText('每行一项，也可用逗号分隔。编码按文本精确匹配。')
        box.addWidget(self.entry)
        box.addWidget(self.upper)
        box.addWidget(self.paste)
        choices=self.bar.values(key) if f.kind in ('tags','enum') else ()
        self.using_list=bool(choices)
        self.chosen=set(old.values if old and old.op in MULTI else ())
        if old:
            self.entry.setText(old.values[0] if old.values else '')
            self.upper.setText(old.values[1] if len(old.values)>1 else '')
            self.paste.setPlainText('\n'.join(old.values))
        self.lookup=QLineEdit()
        self.lookup.setClearButtonEnabled(True)
        self.lookup.setPlaceholderText('查找选项 · 已勾选项会保留')
        self.listing=QListWidget()
        self.listing.setObjectName('joinedChoices')
        self.listing.setMinimumHeight(96)
        self.legend=label('')
        box.addWidget(self.lookup)
        box.addWidget(self.listing,1)
        box.addWidget(self.legend)
        options=tuple(dict.fromkeys((*choices,*sorted(self.chosen))))
        def refill(text):
            selected=[x for x in options if text.casefold() in x.casefold()]
            with QSignalBlocker(self.listing):
                self.listing.clear()
                for item in selected[:500]:
                    cell=QListWidgetItem(item)
                    cell.setCheckState(Qt.CheckState.Checked if item in self.chosen else Qt.CheckState.Unchecked)
                    cell.setToolTip(item)
                    self.listing.addItem(cell)
            self.legend.setText(f'已选 {len(self.chosen)} · 本范围 {len(options)} 项'+
                                (' · 前 500 项，请键入搜索' if len(selected)>500 else ''))
        def picked(item):
            if item.checkState()==Qt.CheckState.Checked: self.chosen.add(item.text())
            else: self.chosen.discard(item.text())
            self.legend.setText(f'已选 {len(self.chosen)} · 本范围 {len(options)} 项')
            changed()
        def mode():
            op=self.op.currentData()
            show=op in MULTI and self.using_list
            for w in (self.lookup,self.listing,self.legend): w.setVisible(show)
            self.paste.setVisible(op in MULTI and not self.using_list)
            self.entry.setVisible(op not in NO_VALUES|MULTI)
            self.upper.setVisible(op=='between')
            example=('2026-12-15' if f.kind=='date' else f.unit or '条件值')
            self.entry.setPlaceholderText('天数' if op=='days' else ('下限 · ' if op=='between' else '')+example)
            self.upper.setPlaceholderText('上限 · '+example)
            self.timer.start(180)
        def changed(*_):
            if self.bar.session.draft is None:
                self.bar.session.draft=self.tree
                self.bar.update_strip()
            self.timer.start(250)
        self.lookup.textChanged.connect(refill)
        self.listing.itemChanged.connect(picked)
        self.op.currentIndexChanged.connect(mode)
        self.op.currentIndexChanged.connect(changed)
        self.entry.textChanged.connect(changed)
        self.upper.textChanged.connect(changed)
        self.paste.textChanged.connect(changed)
        self.entry.returnPressed.connect(self.submit)
        self.upper.returnPressed.connect(self.submit)
        if choices: refill('')
        mode()
        controls=line(button('加入组合继续编辑',partial(self.submit,True),'joinedStage'),None)
        if old:
            controls.addWidget(button('移除本项',partial(self.remove,original)))
        box.addLayout(controls)
        self.back.setText('返回组合')
        if self.entry.isVisible(): self.entry.setFocus()
        elif self.lookup.isVisible(): self.lookup.setFocus()
        elif self.paste.isVisible(): self.paste.setFocus()
        else: self.op.setFocus()

    def modify(self,path):
        obj=child_at(self.tree,path)
        if isinstance(obj,Group): self.groups()
        else: self.value(obj.key,path)

    def refresh(self,path,node):
        pos=self.area.verticalScrollBar().value()
        self.stage_tree(edit(self.tree,path,node))
        self.groups()
        QTimer.singleShot(0,self.area,lambda:self.area.verticalScrollBar().setValue(pos))

    def remove(self,path):
        self.refresh(path,None)

    def add_group(self,path):
        # A placeholder lives only in the draft. Compile blocks empty subgroups.
        group=child_at(self.tree,path)
        self.stage_tree(edit(self.tree,path,replace(group,items=group.items+(Group(),))))
        self.groups()
        QTimer.singleShot(0,self.area,lambda:self.area.verticalScrollBar().setValue(self.area.verticalScrollBar().maximum()))

    def move_node(self,path,dest):
        # Resolve the destination by uid *after* pruning the old path.
        target=child_at(self.tree,dest)
        source=child_at(self.tree,path)
        rest=edit(self.tree,path,None)
        match=next(((p,n) for p,n in walk(rest) if n.uid==target.uid),None)
        if not match:
            self.comment('目标组已不存在，请先添加分组',True)
            return
        p,n=match
        self.refresh((),edit(rest,p,replace(n,items=n.items+(source,))))

    def node_menu(self,path):
        node=child_at(self.tree,path)
        menu=QMenu(self)
        if isinstance(node,Group):
            menu.addAction('取消排除整组' if node.exclude else '排除整组',
                           lambda:self.refresh(path,replace(node,exclude=not node.exclude)))
            if len(self.bar.scopes)>1:
                scope=menu.addMenu('作用范围')
                for typ in self.bar.scopes:
                    act=scope.addAction(SCOPE[typ],lambda _=False,t=typ:self.refresh(path,replace(node,scope=t)))
                    act.setCheckable(True)
                    act.setChecked(node.scope==typ)
        if path:
            parent=child_at(self.tree,path[:-1])
            index=path[-1]
            def switch(i):
                items=list(parent.items)
                items[i],items[index]=items[index],items[i]
                self.refresh(path[:-1],replace(parent,items=tuple(items)))
            menu.addAction('上移',lambda:switch(index-1)).setEnabled(index>0)
            menu.addAction('下移',lambda:switch(index+1)).setEnabled(index<len(parent.items)-1)
            menu.addAction('复制',lambda:self.refresh(path[:-1],replace(parent,items=parent.items+(clone(node),))))
            targets=[p for p,n in walk(self.tree) if isinstance(n,Group)
                     and p!=path[:-1] and p[:len(path)]!=path]
            if targets:
                move=menu.addMenu('移到其他组')
                for p in targets:
                    move.addAction(index_name(p),lambda _=False,q=p:self.move_node(path,q))
            menu.addAction('移除整组' if isinstance(node,Group) else '移除此项',partial(self.remove,path))
        else:
            menu.addAction('清空本次编辑',lambda:self.refresh((),Group()))
        self.bar.popup(menu,self.sender() if isinstance(self.sender(),QWidget) else self.title)

    def groups(self):
        box=self.page('groups','组合筛选',False)
        if len(self.bar.scopes)>1:
            box.addWidget(label('同一组在同一条记录内判断。点组右侧“⋯”选择范围或排除整组。'))
        for path,node in walk(self.tree):
            frame=QFrame()
            frame.setObjectName('groupRow' if isinstance(node,Group) else 'ruleRow')
            body=QVBoxLayout(frame)
            body.setContentsMargins(6,5,6,5)
            body.setSpacing(4)
            extra=button('⋯',partial(self.node_menu,path),'joinedNodeMenu','移动、复制、排除或移除')
            extra.setMaximumWidth(34)
            if isinstance(node,Group):
                title=('排除 · ' if node.exclude else '')+index_name(path)
                if node.scope!='row': title+=' · '+SCOPE[node.scope]
                mode=button('全部满足 ⇄' if node.mode=='and' else '满足任一 ⇄',
                            partial(self.refresh,path,replace(node,mode='or' if node.mode=='and' else 'and')),
                            'groupMode_'+node.uid)
                active(mode,node.mode=='or')
                body.addLayout(line((label(title,'paneHeading'),1), mode, extra))
                body.addLayout(line(button('＋ 条件',partial(self.browse,path),'addRule_'+node.uid),
                                    button('＋ 条件组',partial(self.add_group,path),'addGroup_'+node.uid),None))
            else:
                caption=self.bar.compile(Group((node,))).describe()
                text=label(index_name(path)+'  '+caption[:120])
                text.setToolTip(caption)
                body.addLayout(line((text,1),button('修改',partial(self.modify,path)),extra))
            wrap=line(frame)
            wrap.setContentsMargins(min(32,len(path)*10),0,0,0)
            box.addLayout(wrap)
        if not self.tree:
            box.addWidget(label('先加一条条件，或添加两个条件组，分别设置每组内的判断方式。'))
        if self.history:
            def undo():
                self.tree=self.history.pop()
                self.bar.session.draft=self.tree
                self.groups()
            box.addWidget(button('撤销本次编辑的一步',undo))
        box.addStretch()
        self.timer.start(120)
        self.setFocus()

    def settings(self):
        box=self.page('settings','快捷字段与列',False)
        box.addWidget(label('固定项排在前面，列显隐仅改变显示。隐藏的条件仍然生效。'))
        pins=[b.key for b in self.bar.quick]
        order=pins+[k for k in self.bar.by_key if k not in pins]
        listing=QListWidget()
        listing.setObjectName('joinedPreferences')
        prior=getattr(self,'preferred_field',None)
        for k in order:
            f=self.bar.by_key[k]
            listing.addItem(('★ ' if k in pins else '　')+f.title+(' · 隐藏列' if self.bar.hidden(f) else ''))
            listing.item(listing.count()-1).setData(Qt.ItemDataRole.UserRole,k)
        listing.setMinimumHeight(85)
        box.addWidget(listing,1)
        def change(action):
            ix=listing.currentRow()
            if ix<0: return
            key=order[ix]
            f=self.bar.by_key[key]
            if action=='pin':
                if key in pins: pins.remove(key)
                else: pins.append(key)
            elif action in ('up','down'):
                if key not in pins:
                    self.comment('请先固定此字段',True)
                    return
                old=pins.index(key)
                new=min(len(pins)-1,max(0,old+(1 if action=='down' else -1)))
                pins.insert(new,pins.pop(old))
            elif action=='hide':
                t=self.bar.table
                if not t or f.column is None:
                    self.comment('这个字段不对应本表列',True)
                    return
                if not self.bar.hidden(f) and sum(not t.isColumnHidden(i) for i in range(t.model().columnCount()))<=1:
                    self.comment('至少保留一列',True)
                    return
                toggle=getattr(t,'joined_column_toggle',None)
                if toggle:
                    if not toggle(f.column):
                        self.comment('本页保留识别或操作列，不能隐藏',True)
                        return
                elif f.column in getattr(t,'pinned',()):
                    self.comment('固定识别列不能隐藏',True)
                    return
                else:
                    t.setColumnHidden(f.column,not self.bar.hidden(f))
            elif action=='default':
                pins[:]=self.bar.defaults
            self.preferred_field=key
            self.bar.set_pins(pins)
            self.settings()
        listing.setCurrentRow(order.index(prior) if prior in order else 0)
        if listing.currentItem(): listing.scrollToItem(listing.currentItem())
        box.addLayout(line(button('固定 / 取消',partial(change,'pin')),button('前移',partial(change,'up')),
                           button('后移',partial(change,'down')),None))
        box.addLayout(line(button('显示 / 隐藏列',partial(change,'hide')),button('恢复默认快捷项',partial(change,'default')),None))
        box.addWidget(button('完成',self.fold_editor if self.bar.session.draft else self.cancel))
