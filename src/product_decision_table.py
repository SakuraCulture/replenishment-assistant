"""Shared product table for existing stage-specific edit and review models."""
from collections import Counter
from decimal import Decimal, InvalidOperation
from html import escape

from PySide6.QtCore import QModelIndex, QSignalBlocker, QSortFilterProxyModel, Qt, QTimer, Signal
from PySide6.QtWidgets import (QApplication, QComboBox, QHBoxLayout, QInputDialog, QSplitter, QTextBrowser,
                              QVBoxLayout, QWidget)

import final_list_filters as filters
from final_list_filter_ui import FilterDialog
from final_list_layout import COMPACT, FrozenTable, compact_label, menu_button, toggle
from product_decision_widgets import Groups, group_visibility_control, product_search, scope_navigation
from ui_controls import button, label


def decimal_value(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def signed_difference(value, original):
    current, previous = decimal_value(value), decimal_value(original)
    return current - previous if current is not None and previous is not None else None


def number_text(value):
    return '—' if value is None or value == '' else format(value, 'f') if isinstance(value, Decimal) else str(value)


class ProductProxy(QSortFilterProxyModel):
    def __init__(self, widget):
        super().__init__(widget)
        self.panel = widget
        self.allowed = None
        self.setDynamicSortFilter(False)

    def filterAcceptsRow(self, row, parent):
        return self.allowed is None or row in self.allowed

    def lessThan(self, left, right):
        rows = self.sourceModel().rows
        column = left.column()
        a, b = rows[left.row()][column], rows[right.row()][column]
        if column in self.panel.numeric_columns:
            a, b = decimal_value(a), decimal_value(b)
            return (a is None, a or 0) < (b is None, b or 0)
        return str(a or '').casefold() < str(b or '').casefold()


class ProductTable(QWidget):
    """The source model owns quantities. The table owns only presentation and selection."""

    filtered = Signal()

    def __init__(self, model, parent, *, scene, widths, scope_for, quick_for, groups, numeric,
                 detail_for=None, search_for=None, pinned=(0,), read_only=True):
        super().__init__(parent)
        self.setStyleSheet(COMPACT)
        self.source, self.scope_for, self.quick_for = model, scope_for, quick_for
        self.source.setParent(self)
        self.detail_for = detail_for
        self.search_for = search_for
        self.numeric_fields = {key: caption for key, (caption, _) in numeric.items()}
        self.numeric_positions = {key: column for key, (_, column) in numeric.items()}
        self.numeric_columns = set(self.numeric_positions.values())
        self.spec, self.rules = {}, {}
        self.tokens, self.scopes = [], []
        self.updating_scope = False
        self.preferences = getattr(QApplication.instance(), 'reading_settings', {}).setdefault('product_decisions', {}).setdefault(scene, {})
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.search = product_search()
        self.search.setMinimumWidth(145)
        row.addWidget(self.search, 1)
        self.conditions = button('高级筛选', self.open_filters)
        row.addWidget(self.conditions)
        self.combo_filters, self.combo_menu = menu_button('筛选条件', self)
        self.combo_menu.aboutToShow.connect(self.filter_actions)
        row.addWidget(self.combo_filters)
        fields, self.field_menu = menu_button('字段', self)
        self.field_menu.aboutToShow.connect(self.field_actions)
        row.addWidget(fields)
        row.addWidget(button('重置筛选', self.reset))
        self.left_toggle = toggle('分组与范围', self.preferences.get('left', True))
        self.right_toggle = toggle('商品详情', self.preferences.get('right', True))
        row.addWidget(self.left_toggle)
        row.addWidget(self.right_toggle)
        root.addLayout(row)
        self.indicator = compact_label('', muted=True)
        root.addWidget(self.indicator)

        split = QSplitter(Qt.Orientation.Horizontal)
        split.setChildrenCollapsible(False)
        left = QWidget(split)
        navigation = QVBoxLayout(left)
        navigation.setContentsMargins(0, 0, 0, 0)
        self.stores = QComboBox()
        self.warehouses = QComboBox()
        navigation.addLayout(scope_navigation(self.stores, left))
        navigation.addWidget(self.warehouses)
        captions = {'all': '全部商品', **groups}
        self.groups = Groups((('业务分组', tuple(captions)),), captions, self.preferences, pinned=('all',))
        navigation.addWidget(group_visibility_control(self.groups))
        navigation.addWidget(self.groups, 1)
        self.groups.select('all')

        self.proxy = ProductProxy(self)
        self.proxy.setSourceModel(model)
        self.view = FrozenTable(self.proxy, self.preferences, split, pinned=pinned, widths=widths,
                                read_only=read_only, daily_order=False)
        self.view.setSelectionMode(self.view.SelectionMode.ExtendedSelection)
        self.view.frozen.setSelectionMode(self.view.SelectionMode.ExtendedSelection)
        for index in range(model.columnCount()):
            shown = self.preferences.get('fields', {}).get(str(index), True)
            self.view.setColumnHidden(index, index not in pinned and not shown)
        self.details = QTextBrowser(split)
        self.details.setOpenLinks(False)
        self.details.setMinimumWidth(180)
        split.addWidget(left)
        split.addWidget(self.view)
        split.addWidget(self.details)
        split.setStretchFactor(1, 1)
        split.setSizes([190, 750, 240])
        from joined_filter import Field
        from joined_fields import columns
        from joined_filter_ui import FilterBar
        num={c:Field(k,t,'money' if '金额' in t or '货值' in t else 'number')
             for k,(t,c) in numeric.items()}
        spec=columns(model.headers,mapping=num)
        self.quick_keys={k:'quick.'+str(k) for k in groups}
        spec=(*spec,*(Field(self.quick_keys[k],title,'flag') for k,title in groups.items()),
              Field('scope.store','当前门店编码','code'),Field('scope.wh','当前供货仓','enum'))
        self.joined=FilterBar('decision.'+scene,spec,self,table=self.view,detail=self.details,
            scope_note='在当前业务范围查找 · 分组可多选，原单核对范围不变',
            choices=self.joined_options,compact=True,pins=tuple(self.numeric_fields)[:2])
        self.joined.attach(self.view.frozen,{f.column:f.key for f in spec if f.column in pinned})
        self.joined.changed.connect(self.refresh)
        self.groups.combine=self.toggle_group
        root.addWidget(self.joined)
        root.addWidget(split, 1)

        def panes(*_):
            self.preferences.update(left=self.left_toggle.isChecked(), right=self.right_toggle.isChecked())
            left.setVisible(self.left_toggle.isChecked())
            self.details.setVisible(self.right_toggle.isChecked())
        self.left_toggle.toggled.connect(panes)
        self.right_toggle.toggled.connect(panes)
        panes()

        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.refresh)
        self.search.textChanged.connect(lambda: self.timer.start(185))
        self.search.returnPressed.connect(self.refresh)
        self.stores.currentIndexChanged.connect(self.refresh)
        self.warehouses.currentIndexChanged.connect(self.refresh)
        self.groups.selected.connect(self.refresh)
        model.modelReset.connect(self.reindex)
        model.rowsInserted.connect(self.reindex)
        model.rowsRemoved.connect(self.reindex)
        model.dataChanged.connect(self.changed)
        self.view.selectionModel().currentChanged.connect(self.refresh_detail)
        self.reindex()

    def joined_options(self,key):
        f=self.joined.by_key[key]
        if key=='scope.wh':return {x[2] for x in self.scopes}
        if f.column is None:return ()
        return {str(r[f.column]) for r in self.source.rows if r[f.column] is not None}

    def toggle_group(self,key):
        from joined_filter import Rule
        with QSignalBlocker(self.groups):
            self.groups.select('all')
        if key=='all':
            if self.joined.plan: self.joined.clear()
            else: self.refresh()
        else:
            self.joined.toggle(Rule(self.quick_keys[key],'yes'))

    def field_actions(self):
        self.field_menu.clear()
        for i, title in enumerate(self.source.headers):
            if i in self.view.pinned:
                continue
            action = self.field_menu.addAction(title)
            action.setCheckable(True)
            action.setChecked(not self.view.isColumnHidden(i))
            action.toggled.connect(lambda on, column=i: self.set_field(column, on))

    def set_field(self, column, visible):
        self.view.setColumnHidden(column, not visible)
        self.preferences.setdefault('fields', {})[str(column)] = visible

    def open_filters(self):
        dialog = FilterDialog((), self.spec, self, numeric_fields=self.numeric_fields)
        if dialog.exec():
            self.set_spec(dialog.spec)
        dialog.deleteLater()

    def set_spec(self, spec):
        self.spec = spec
        self.rules = filters.compile_spec(spec)['numbers']
        self.refresh()

    def filter_actions(self):
        menu = self.combo_menu
        menu.clear()
        self.joined.add_to_menu(menu)
        for _, key, title in filters.conditions(self.spec, self.numeric_fields):
            menu.addAction('移除 '+title, lambda checked=False, k=key:
                           self.set_spec({'numbers': {code: value for code, value in self.spec['numbers'].items() if code != k}}))
        menu.addAction('清除全部筛选', self.reset)
        menu.addAction('保存常用组合', self.save_combo)
        for name, value in self.preferences.get('filters', {}).items():
            menu.addAction('采用 '+name, lambda checked=False, saved=value: self.load_combo(saved))

    def save_combo(self):
        if self.joined.plan:
            self.joined.save_view()
            return
        name, ok = QInputDialog.getText(self, '保存常用组合', '组合名称')
        if ok and name.strip():
            self.preferences.setdefault('filters', {})[name.strip()] = {
                'search': self.search.text(), 'spec': self.spec, 'group': self.group_key()}

    def load_combo(self, saved):
        try:
            if self.joined.session.draft is not None:
                raise ValueError('请先处理当前筛选草稿')
            if (not isinstance(saved,dict) or set(saved)!={'search','spec','group'}
                    or saved['group'] not in self.groups.items or set(saved['spec'])-{'numbers'}):
                raise ValueError('原有字段或分组不可用')
            filters.validate_numbers(saved['spec'].get('numbers',{}), self.numeric_fields)
        except (ValueError,TypeError,KeyError,AttributeError) as exc:
            self.joined.note('视图未应用，保留原条件 · '+str(exc))
            return
        with QSignalBlocker(self.search), QSignalBlocker(self.groups):
            self.search.setText(saved['search'])
            self.groups.select(saved['group'] if saved['group'] in self.groups.items else 'all')
        if self.joined.plan: self.joined.clear()
        self.set_spec(saved['spec'])

    def group_key(self):
        return self.groups.current_key or 'all'

    def reset(self):
        with QSignalBlocker(self.search), QSignalBlocker(self.groups), QSignalBlocker(self.stores), QSignalBlocker(self.warehouses):
            self.search.clear()
            self.groups.select('all')
            self.stores.setCurrentIndex(0)
            self.warehouses.setCurrentIndex(0)
        self.spec, self.rules = {}, {}
        if self.joined.plan: self.joined.clear()
        else: self.refresh()

    def token(self, index):
        extra = self.search_for(index) if self.search_for else ()
        return ' '.join(str(cell) for cell in (*self.source.rows[index], *extra) if cell is not None).casefold()

    def reindex(self, *_):
        self.scopes = [self.scope_for(i) for i in range(len(self.source.rows))]
        self.tokens = [self.token(i) for i in range(len(self.source.rows))]
        self.scope_choices()
        self.refresh()

    def scope_choices(self):
        stores = {key: name for key, name, _ in self.scopes if key}
        warehouses = dict.fromkeys(warehouse for _, _, warehouse in self.scopes if warehouse)
        self.updating_scope = True
        try:
            for combo, caption, values in ((self.stores, '全部门店', stores), (self.warehouses, '全部供货仓', {w:w for w in warehouses})):
                previous = combo.currentData()
                with QSignalBlocker(combo):
                    combo.clear()
                    if len(values) != 1:
                        combo.addItem(caption, '')
                    for key, name in values.items():
                        combo.addItem(name, key)
                    combo.setCurrentIndex(max(0, combo.findData(previous)))
                combo.setEnabled(len(values) > 1)
                combo.currentIndexChanged.emit(combo.currentIndex())
        finally:
            self.updating_scope = False

    def changed(self, first, last, *_):
        scope_changed = False
        if first.isValid() and last.isValid():
            for i in range(first.row(), last.row()+1):
                self.tokens[i] = self.token(i)
                scope = self.scope_for(i)
                scope_changed |= self.scopes[i] != scope
                self.scopes[i] = scope
        if scope_changed:
            self.scope_choices()
        self.refresh_detail()
        self.timer.start(0)

    def refresh(self, *_):
        if self.updating_scope:
            return
        self.timer.stop()
        terms = tuple(self.search.text().casefold().split())
        group = self.group_key()
        store, warehouse = self.stores.currentData(), self.warehouses.currentData()
        from joined_fields import fact
        from joined_filter import Outcome
        counts, visible = Counter(), set()
        pending=[]
        total=0
        plan=self.joined.plan
        for i, (code, _, wh) in enumerate(self.scopes):
            if (store and store != code or warehouse and warehouse != wh
                    or any(term not in self.tokens[i] for term in terms)):
                continue
            values = self.source.rows[i]
            if any(not filters.numeric_accepts(decimal_value(values[self.numeric_positions[key]]), rule)
                   for key, rule in self.rules.items()):
                continue
            flags = ('all', *self.quick_for(i))
            counts.update(flags)
            if group in flags:
                total+=1
                if plan:
                    value=fact(self.joined.fields,values,needed=plan.used)
                    value.update({'scope.store':code or None,'scope.wh':wh or None})
                    value.update((k,flag in flags) for flag,k in self.quick_keys.items() if k in plan.used)
                    result=plan.test(value)
                    if result is None: pending.append(i)
                    if result is not True: continue
                visible.add(i)
        self.joined.accept(Outcome(tuple(sorted(visible)),tuple(pending),total) if plan else None)
        self.groups.mark_combined({k for k,v in self.quick_keys.items() if v in plan.used})
        if visible != self.proxy.allowed:
            self.proxy.allowed = visible
            self.proxy.invalidate()
        self.groups.update_counts(counts)
        spec = filters.description(self.spec, self.numeric_fields)
        self.combo_filters.setText(f'筛选条件（{len(self.rules)+self.joined.rule_count()}）')
        if plan:
            self.combo_filters.setToolTip(plan.describe())
        else:
            self.combo_filters.setToolTip(spec)
        note = f'当前筛选 {len(visible):,} / {len(self.source.rows):,} 条 · {self.groups.captions.get(group, "全部商品")}'
        if spec:
            note += ' · ' + spec
        self.indicator.setText(note)
        self.indicator.setToolTip(note)
        self.refresh_detail()
        self.filtered.emit()

    def focus_source(self, row, column=0):
        index = self.proxy.mapFromSource(self.source.index(row, column))
        if index.isValid():
            self.view.setCurrentIndex(index)
            self.view.scrollTo(index)

    def selected_rows(self):
        return [self.proxy.mapToSource(index).row() for index in self.view.selectionModel().selectedRows()]

    def current_row(self):
        return self.proxy.mapToSource(self.view.currentIndex()).row()

    def refresh_detail(self, *_):
        index = self.current_row()
        if not 0 <= index < len(self.source.rows):
            self.details.setPlainText('选择商品查看本次业务依据。')
            return
        sections = (self.detail_for(index) if self.detail_for else
                    [('商品依据', list(zip(self.source.headers, self.source.rows[index])))])
        body = []
        for title, items in sections:
            body.append(f"<h4 style='color:#176C63'>{escape(title)}</h4>")
            body.extend(f'{escape(key)}　{escape(number_text(value))}<br>' for key, value in items)
        self.details.setHtml(''.join(body))
