"""Accessible creation flow for policy orders."""
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
import re

from PySide6.QtCore import QDateTime, QSignalBlocker, QTime, QTimer, Qt, Signal
from PySide6.QtGui import QAccessible, QAccessibleEvent
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDateTimeEdit, QDialog, QFileDialog, QFormLayout,
    QHBoxLayout, QLabel, QLineEdit, QListWidget, QPlainTextEdit, QScrollArea,
    QSpinBox, QStackedWidget, QTableWidget, QTableWidgetItem, QTimeEdit, QVBoxLayout, QWidget)

from app_defaults import WAREHOUSES
from business_ui import run
from jst_allocation import number, text
import policy_targets as targets
import special_plans as plans
from table_readability import fit_window, install as readable_table
from ui_controls import button, label


def named(widget, name):
    widget.setAccessibleName(name)
    return widget


def alert(widget, text):
    widget.setText(text)
    widget.setAccessibleDescription(text)
    event=QAccessibleEvent(widget,QAccessible.Event.Alert)
    QAccessible.updateAccessibility(event)


def download_template(parent, status, mode, *, detail, daily=True):
    name = '政策单_'+mode+'_门店执行明细' if detail else '政策单_纯商品'
    if mode==plans.LINE_PLAN and not detail:name='政策单_商品与每店默认数量'
    filename, selected = QFileDialog.getSaveFileName(parent, '保存政策导入模板', name+'.xlsx',
                                                       'Excel (*.xlsx);;CSV (*.csv)')
    if not filename:
        return
    path = Path(filename)
    try:
        if not path.suffix:
            path = path.with_suffix('.csv' if '*.csv' in selected else '.xlsx')
            if path.exists():
                raise ValueError('同名模板已存在，请选择其他名称或带扩展名重新保存')
        if path.suffix.lower() not in ('.xlsx','.csv'):
            raise ValueError('请选择 Excel (.xlsx) 或 CSV (.csv)')
        targets.template(path, detail=detail, mode=mode, daily=daily)
        step = ('选「'+mode+'」，点「导入门店执行明细」' if detail else '在「选商品」点「导入纯商品」')
        if mode==plans.LINE_PLAN:
            step='在「选品填量」点「'+('导入门店执行明细' if detail else '导入商品')+'」'
        alert(status, '已保存 '+str(path)+'。请从第 2 行填写，再'+step+'。')
    except (ValueError, OSError) as exc:
        alert(status, '模板未保存 · '+str(exc))


def focus_outline(widget):
    widget.setStyleSheet(
        'QLineEdit:focus,QDateTimeEdit:focus,QTimeEdit:focus,QSpinBox:focus,QComboBox:focus,'
        'QPushButton:focus,QTableWidget:focus,QListWidget:focus{border:2px solid palette(highlight);}')


def field(layout, name, widget):
    title = QLabel(name)
    title.setBuddy(widget)
    layout.addRow(title, named(widget, name))
    return widget


def choice(values):
    result = QComboBox()
    result.addItems(values)
    return result


def scroll(page):
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setWidget(page)
    return area


class Picker(QWidget):
    PAGE_SIZE = 50
    selection_changed = Signal()

    def __init__(self, name, columns, parent=None, *, selected_list=True, extra_fields=(), extra_record=None):
        super().__init__(parent)
        self.keys = {}
        self.checked = {}
        self.matches = []
        self.page = 0
        self.predicate = lambda key: True
        self.extra_record=extra_record
        root = QVBoxLayout(self)
        self.filters = QHBoxLayout()
        root.addLayout(self.filters)
        self.search = named(QLineEdit(), '搜索'+name)
        self.search.setPlaceholderText('搜索名称或编码')
        self.filters.addWidget(self.search, 2)
        body = QHBoxLayout()
        self.table = named(QTableWidget(0, len(columns)+1), name+'候选')
        from joined_filter_ui import bind_cells
        from joined_fields import column_key
        self.joined = bind_cells('selector.'+column_key(name+'|'.join(columns)),self,root,self.table,
            columns,self.rebuild,offset=1,scope='在可选'+name+'内筛选 · 跨页保留已选',
            rows=lambda:self.keys.values(),compact=True,extra_fields=extra_fields)
        self.table.setHorizontalHeaderLabels(('勾选', *columns))
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setStretchLastSection(True)
        readable_table(self.table)
        body.addWidget(self.table, 4)
        self.selected = named(QListWidget(), '已选'+name)
        if selected_list:
            side = QVBoxLayout()
            side.addWidget(QLabel('已选'+name))
            side.addWidget(self.selected, 1)
            side.addWidget(button('移除高亮项', self.remove_current))
            body.addLayout(side, 1)
        else:
            self.selected.hide()
        root.addLayout(body, 1)
        actions = QHBoxLayout()
        self.prev = button('上一页', lambda: self.turn(-1))
        self.next = button('下一页', lambda: self.turn(1))
        self.all_page = button('勾选本页', lambda: self.select(self.page_keys()))
        self.all_matches = button('勾选全部筛选结果', lambda: self.select(self.matches))
        for control in (self.prev, self.next, self.all_page, self.all_matches, button('清空勾选', self.clear)):
            actions.addWidget(control)
        root.addLayout(actions)
        self.status = named(label('', 'muted'), name+'筛选和勾选统计')
        root.addWidget(self.status)
        self.table.itemChanged.connect(self.changed)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.rebuild)
        self.search.textChanged.connect(self.search_pending)

    def search_pending(self,*_):
        # A paste followed immediately by “select all” must not mark old rows.
        self.timer.start(140)
        for btn in (self.prev,self.next,self.all_page,self.all_matches):
            btn.setEnabled(False)
        self.status.setText(f'正在筛选 · 已选 {len(self.checked)} · 请等当前结果就绪')

    def set_rows(self, rows):
        self.keys = dict(rows)
        self.checked = {key: None for key in self.checked if key in self.keys}
        self.rebuild()

    def page_keys(self):
        start = self.page*self.PAGE_SIZE
        return self.matches[start:start+self.PAGE_SIZE]

    def rebuild(self, *_):
        self.timer.stop()
        term = self.search.text().casefold().split()
        self.matches = [key for key, row in self.keys.items() if self.predicate(key)
                        and all(t in ' '.join(map(str, row)).casefold() for t in term)]
        if getattr(self,'joined_sites',None):
            self.matches=self.joined.match(self.matches,self.joined_sites,lambda k:k,related=True)
        elif self.extra_record is not None:
            from joined_fields import fact
            def project(key):
                return {**fact(self.joined.fields,self.keys[key],offset=1),**self.extra_record(key)}
            self.matches=self.joined.match(self.matches,project,lambda k:k)
        else:
            self.matches = self.joined.match_cells(self.matches,self.keys.__getitem__,lambda k:k,offset=1)
        self.page = 0
        self.draw()

    def turn(self, delta):
        self.page += delta
        self.draw()

    def draw(self):
        current = self.table.currentItem()
        current_key = self.table.item(current.row(), 0).data(Qt.ItemDataRole.UserRole) if current else None
        column = current.column() if current else 0
        with QSignalBlocker(self.table):
            keys = self.page_keys()
            self.table.setRowCount(len(keys))
            for i, key in enumerate(keys):
                row = self.keys[key]
                item = QTableWidgetItem('已选' if key in self.checked else '未选')
                item.setData(Qt.ItemDataRole.UserRole, key)
                item.setData(Qt.ItemDataRole.AccessibleTextRole, '勾选 '+str(row[0]))
                item.setCheckState(Qt.CheckState.Checked if key in self.checked else Qt.CheckState.Unchecked)
                self.table.setItem(i, 0, item)
                for j, value in enumerate(row, 1):
                    cell = QTableWidgetItem('' if value is None else str(value))
                    self.table.setItem(i, j, cell)
                    cell.setToolTip(cell.text())
            if current_key in keys:
                self.table.setCurrentCell(keys.index(current_key), column)
            elif keys and (not self.joined.plan or current_key is None):
                self.table.setCurrentCell(0, 0)
            elif current_key is not None and self.joined.plan:
                self.table.setCurrentCell(-1, -1)
        self.prev.setEnabled(self.page > 0)
        self.next.setEnabled((self.page+1)*self.PAGE_SIZE < len(self.matches))
        self.all_page.setEnabled(bool(keys))
        self.all_matches.setEnabled(bool(self.matches))
        self.all_matches.setText(f'勾选全部筛选结果（{len(self.matches)}）')
        self.all_matches.setAccessibleName(self.all_matches.text())
        self.update_selection()
        if self.timer.isActive():self.search_pending()

    def changed(self, item):
        if item.column() == 0:
            key = item.data(Qt.ItemDataRole.UserRole)
            enabled=item.checkState() == Qt.CheckState.Checked
            if enabled:
                self.checked[key] = None
            else:
                self.checked.pop(key, None)
            with QSignalBlocker(self.table):
                item.setText('已选' if enabled else '未选')
            self.update_selection()

    def select(self, keys):
        self.checked.update(dict.fromkeys(key for key in keys if key in self.keys))
        self.draw()

    def clear(self):
        self.checked.clear()
        self.draw()

    def remove_current(self):
        index = self.selected.currentRow()
        if index >= 0:
            self.checked.pop(list(self.checked)[index])
            self.draw()
            if self.selected.count():
                self.selected.setCurrentRow(min(index, self.selected.count()-1))

    def update_selection(self):
        index = self.selected.currentRow()
        self.selected.clear()
        self.selected.addItems([f'{self.keys[k][0]} · {k}' for k in self.checked])
        if index >= 0 and self.selected.count():
            self.selected.setCurrentRow(min(index, self.selected.count()-1))
        pages = max(1, (len(self.matches)+self.PAGE_SIZE-1)//self.PAGE_SIZE)
        outside = len(self.checked.keys() - set(self.matches)) if self.checked else 0
        self.status.setText(f'筛选结果 {len(self.matches)} · 第 {self.page+1}/{pages} 页 · 已选 {len(self.checked)}'
                            + (f' · 筛选外已选 {outside}' if outside else ''))
        self.selection_changed.emit()


class PolicyEditor(QDialog):
    STEPS = ('定目标', '选门店', '选商品', '配置执行', '核对发布')
    PRODUCT_PICKER = Picker
    allow_warehouse_revision = False

    def __init__(self, parent, catalog, original=None):
        super().__init__(parent)
        self.catalog, self.original = catalog, original
        self.details = {}
        self.line_edits = {}
        self.review_rows = []
        self.value = None
        self.setWindowTitle('修订政策订单' if original else '新建政策订单')
        fit_window(self, 1200, 790)
        focus_outline(self)
        root = QVBoxLayout(self)
        self.heading = label('', 'section')
        root.addWidget(self.heading)
        self.pages = QStackedWidget()
        root.addWidget(self.pages, 1)
        self.make_pages()
        self.error = named(QLabel(), '当前步骤问题')
        self.error.setWordWrap(True)
        root.addWidget(self.error)
        actions = QHBoxLayout()
        actions.addWidget(button('取消', self.reject))
        actions.addStretch()
        self.back = button('上一步', self.previous)
        self.forward = button('下一步', self.forward_step, True)
        actions.addWidget(self.back)
        actions.addWidget(self.forward)
        root.addLayout(actions)
        if original:
            self.load_original(original)
        self.show_step(0)

    def make_pages(self):
        self.make_goal()
        self.make_stores()
        self.make_products()
        self.make_execution()
        self.make_review()

    def make_goal(self):
        page = QWidget()
        form = QFormLayout(page)
        self.name = field(form, '政策名称', QLineEdit())
        self.mode = field(form, '目标类型', choice(plans.MODES))
        self.explanation = QLabel()
        self.explanation.setWordWrap(True)
        form.addRow(self.explanation)
        self.quantity = field(form, '统一目标数量', QLineEdit('1'))
        self.quantity_caption = form.labelForField(self.quantity)
        self.default_unit=None
        if self.original and self.original.get('execution')!='daily':
            self.default_unit=field(form,'档案缺单位时采用',QLineEdit())
            self.legacy_goal_form=form
        self.k = field(form, '每店任选款数', QSpinBox())
        self.k.setRange(1, 30000)
        self.maintain = QCheckBox('持续维持到截止日')
        self.require_reply = QCheckBox('收集门店确认后分配')
        form.addRow(self.maintain)
        form.addRow(self.require_reply)
        self.combined = QCheckBox('随日常补货下单（启用政策后生效）')
        self.combined.setChecked(True)
        self.combined.setEnabled(False)
        form.addRow(self.combined)
        self.additional = QCheckBox('日常之外额外补（默认日常可抵扣）')
        form.addRow(self.additional)
        self.combined.toggled.connect(self.mode_changed)
        imports = QHBoxLayout()
        imports.addWidget(button('下载门店明细模板', lambda: self.save_template(True)))
        imports.addWidget(button('导入门店执行明细', lambda: self.import_file(True)))
        form.addRow(imports)
        self.template_hint = QLabel()
        self.template_hint.setWordWrap(True)
        form.addRow(self.template_hint)
        self.mode.currentTextChanged.connect(self.mode_changed)
        self.mode_changed()
        self.pages.addWidget(scroll(page))

    def mode_changed(self, *_):
        mode = self.mode.currentText()
        messages = {
            '固定新增': '在现有持有量之外按批准数量铺货。',
            '持有下限': '按门店可用与在途之和核对目标。',
            '任选款': '从所选商品中按不同 SKU 核对每店达标款数。',
            '门店确认量': '发布各店上限，按门店明确回复的数量安排。',
        }
        self.additional.setEnabled(mode=='固定新增' and self.combined.isChecked())
        if self.combined.isChecked() and mode=='固定新增':
            messages[mode]='政策期内新增数量可由日常补货抵扣。勾选额外补才在日常基准之上追加。'
        self.explanation.setText(messages[mode])
        daily=self.combined.isChecked()
        if self.default_unit is not None:
            self.legacy_goal_form.setRowVisible(self.default_unit,not daily)
        self.template_hint.setText('从第 2 行填写'+'、'.join(targets.detail_columns(mode,daily))+'。编码保留为文本。'
                                   +('数量按 SKU 最小单位填写，供货仓可留空。' if daily else '')
                                   +'只有商品编码时可在「选商品」下载纯商品模板。')
        caption = '统一'+targets.quantity_label(mode)
        self.quantity_caption.setText(caption)
        self.quantity.setAccessibleName(caption)
        self.k.setEnabled(mode == '任选款')
        self.maintain.setEnabled(mode in ('任选款', '持有下限'))

    def make_stores(self):
        page = self.store_picker = Picker('门店', ('名称', '门店编码', '区域', '供货仓'))
        self.store_warehouse = named(choice(('全部供货仓', *WAREHOUSES)), '门店供货仓筛选')
        page.filters.addWidget(self.store_warehouse)
        regions=sorted({r.get('region') for r in self.catalog.stores.values() if r.get('region')})
        self.region=named(choice(('全部区域',*regions)), '门店区域筛选')
        page.filters.addWidget(self.region)
        def applies(code):
            route=self.catalog.route(code)
            return ((self.store_warehouse.currentIndex()==0 or self.store_warehouse.currentText() in route.values())
                    and (self.region.currentIndex()==0 or self.region.currentText()==self.catalog.stores[code].get('region')))
        page.predicate = applies
        self.store_warehouse.currentIndexChanged.connect(page.rebuild)
        self.region.currentIndexChanged.connect(page.rebuild)
        self.refresh_stores()
        self.pages.addWidget(page)

    def refresh_stores(self):
        self.store_picker.set_rows((code, (data.get('name') or code, code, data.get('region') or '',
                                          '／'.join(str(self.catalog.route(code).get(k)) for k in ('primary', 'secondary')
                                                   if self.catalog.route(code).get(k)) or '供货仓待定'))
                                   for code, data in sorted(self.catalog.stores.items()))

    def make_products(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        plan=self.import_mode()==plans.LINE_PLAN
        self.product_picker = self.PRODUCT_PICKER('商品', ('名称', '编码', '分类', '标签', *WAREHOUSES, '供货覆盖'))
        catalog = self.catalog
        cats = sorted({str(a['分类']) for sku, variants in catalog.products.items() if sku not in catalog.restricted
                       for a in variants.values() if a.get('分类')})
        from admission import tags
        tag_names = sorted({tag for variants in catalog.products.values() for a in variants.values() for tag in tags(a.get('商品标签'))})
        filters = (
            ('仓', ('全部仓', *WAREHOUSES)), ('分类', ('全部分类', *cats)),
            ('标签', ('全部标签', *tag_names)),
            ('状态', ('全部状态', '启用', '备用', '禁用')),
            ('仓可用量', ('全部库存', '有货', '零库存', '待核')),
            ('供货覆盖', ('全部覆盖范围', '全部已选门店可供', '部分门店可供')),
        )
        widgets = {}
        for offset in range(0, len(filters), 3):
            row = QHBoxLayout()
            for name, values in filters[offset:offset+3]:
                combo = named(choice(values), '商品'+name+'筛选')
                caption = QLabel(name)
                caption.setBuddy(combo)
                row.addWidget(caption)
                row.addWidget(combo, 1)
                combo.currentIndexChanged.connect(self.product_picker.rebuild)
                widgets[name] = combo
                if plan and name=='供货覆盖':
                    caption.hide()
                    combo.hide()
            layout.addLayout(row)
        self.product_filters = widgets
        self.coverage = {}
        self.product_picker.predicate = self.product_matches
        actions = QHBoxLayout()
        for name, fn in (
            ('下载商品模板' if plan else '下载纯商品模板', lambda: self.save_template(False)),
            ('导入商品' if plan else '导入纯商品', lambda: self.import_file(False)), ('粘贴商品编码', self.paste_codes),
            ('下载门店明细模板', lambda: self.save_template(True)),
            ('导入门店执行明细', lambda: self.import_file(True)),
        ):
            actions.addWidget(button(name, fn))
        layout.addLayout(actions)
        self.detail_summary = QLabel()
        layout.addWidget(self.detail_summary)
        layout.addWidget(self.product_picker, 1)
        self.pages.addWidget(page)

    def product_matches(self, sku):
        f = self.product_filters
        wh, category, tag, status, stock, cover = (f[n].currentText() if f[n].currentIndex() else ''
                                                   for n in ('仓', '分类', '标签', '状态', '仓可用量', '供货覆盖'))
        coverage = self.coverage.get(sku, 0)
        total = len(self.store_picker.checked)
        if cover == '全部已选门店可供' and coverage != total or cover == '部分门店可供' and not 0 < coverage < total:
            return False
        from admission import tags
        from input_adapter import numeric
        for warehouse, item in self.catalog.products[sku].items():
            if wh and wh != warehouse or category and category != item.get('分类'):
                continue
            if tag and tag not in tags(item.get('商品标签')) or status and status != item.get('商品状态'):
                continue
            quantity = numeric(item.get('可用数'))
            stock_label = '待核' if not isinstance(quantity, (int, float)) else '有货' if quantity > 0 else '零库存'
            if not stock or stock_label == stock:
                return True
        return False

    def refresh_products(self):
        stores = list(self.store_picker.checked)
        routes = Counter(tuple(self.catalog.route(s).get(k) for k in ('primary', 'secondary')) for s in stores)
        rows = []
        from jst_allocation import status_issue
        from admission import tags
        for sku, variants in self.catalog.products.items():
            if sku in self.catalog.restricted:
                continue
            count = sum(n for route, n in routes.items() if any(w in variants and not status_issue(variants[w]) for w in route))
            self.coverage[sku] = count
            group = list(variants.values())
            def summary(warehouse):
                item=variants.get(warehouse)
                if not item:
                    return '无档案'
                stock=item.get('可用数')
                return f'{item.get("商品状态") or "待核"} · {stock if stock is not None else "待核"}'
            headings=tuple(summary(w) for w in WAREHOUSES)
            rows.append((sku, (group[0].get('商品名称') or sku, sku,
                               '／'.join(dict.fromkeys(str(a['分类']) for a in group if a.get('分类'))),
                               '／'.join(sorted({t for a in group for t in tags(a.get('商品标签'))})),
                               *headings, f'{count}/{len(stores)} 家可供')))
        self.product_picker.set_rows(rows)
        self.detail_summary.setText(f'已导入逐店目标 {len(self.details)} 行')

    def make_execution(self):
        page = QWidget()
        form = QFormLayout(page)
        self.strategy = field(form, '仓不足时的分配规则', choice(('覆盖优先','优先配齐')))
        now = datetime.now(plans.BEIJING).replace(tzinfo=None, microsecond=0)
        self.start = field(form, '北京时间开始', QDateTimeEdit(QDateTime(now)))
        self.end = field(form, '北京时间截止（不含）', QDateTimeEdit(QDateTime(now+timedelta(days=7))))
        for date in (self.start, self.end):
            date.setDisplayFormat('yyyy-MM-dd HH:mm:ss')
            date.setCalendarPopup(True)
        self.daily = field(form, '持续维持的每日核对时间', QTimeEdit(QTime(9, 0)))
        self.daily.setDisplayFormat('HH:mm')
        self.quota = field(form, '政策总配额（可空）', QLineEdit())
        self.reason = field(form, '发布或修订依据', QLineEdit('首次发布' if self.original is None else ''))
        self.scopes = {}
        note=QLabel('随日常作业执行时，时间、分配顺序和平台账号沿用日常仓单。旧独立政策可在下方维护平台编码。')
        note.setWordWrap(True)
        form.addRow(note)
        for wh in WAREHOUSES:
            line = QHBoxLayout()
            fields = {}
            for key, name in (('account','聚水潭企业编码'), ('shop','聚水潭店铺编码'),
                              ('merchant','翱象商家编码'), ('supplier','供应商编码')):
                edit = named(QLineEdit(), wh+name)
                edit.setPlaceholderText(name)
                if key == 'supplier':
                    edit.setText(self.catalog.suppliers.get(wh, ''))
                elif key=='merchant':
                    edit.setText(self.catalog.merchant)
                fields[key] = edit
                line.addWidget(edit, 1)
            self.scopes[wh] = fields
            form.addRow(wh+' 默认供货信息', line)
        self.pages.addWidget(scroll(page))

    def make_review(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        self.review_note = QLabel()
        self.review_note.setWordWrap(True)
        layout.addWidget(self.review_note)
        self.grid = named(QTableWidget(0, 7), '门店商品目标核对表')
        self.grid.setHorizontalHeaderLabels(('采用', '门店', '商品编码', '供货仓', '商品名称', '目标数量', '核对结果'))
        from joined_filter_ui import readonly_table
        self.legacy_query=readonly_table('policy.legacy',self,layout,self.grid,
            ['采用','门店编码','商品编码','供货仓','说明','目标数量','核对结果'],skip=(0,),
            scope='仅定位 · 采用按全表复核')
        layout.addWidget(self.grid, 1)
        self.grid.itemChanged.connect(self.change_target)
        readable_table(self.grid)
        self.pages.addWidget(page)

    def show_step(self, index):
        self.pages.setCurrentIndex(index)
        self.heading.setText(f'第 {index+1} 步 · {self.STEPS[index]}')
        self.back.setEnabled(index != 0)
        self.forward.setText('确认发布' if index == 4 else '下一步')
        self.error.clear()
        if index == 2:
            self.refresh_products()
        if index == 3:
            combined=self.combined.isChecked()
            self.daily.setEnabled(not combined and self.maintain.isEnabled() and self.maintain.isChecked())
            self.strategy.setEnabled(not combined)
            for fields in self.scopes.values():
                for edit in fields.values():edit.setEnabled(not combined)
        if index == 4:
            self.review()
        target = (self.name, self.store_picker.search, self.product_picker.search, self.strategy, self.grid)[index]
        target.setFocus(Qt.FocusReason.OtherFocusReason)

    def previous(self):
        self.show_step(self.pages.currentIndex()-1)

    def forward_step(self):
        step = self.pages.currentIndex()
        try:
            if step == 0:
                plans.required(self.name.text(), '政策名称')
            if step == 1 and not self.store_picker.checked:
                raise ValueError('请勾选门店，或先导入逐店明细')
            if step == 2 and not self.product_picker.checked and not self.details:
                raise ValueError('请勾选商品或导入门店执行明细')
            if step == 4:
                self.publish()
            else:
                self.show_step(step+1)
        except (ValueError, OSError) as exc:
            alert(self.error,str(exc))

    def import_mode(self):
        return self.mode.currentText()

    def save_template(self, detail):
        mode=self.import_mode()
        download_template(self, self.error, mode, detail=detail, daily=mode==plans.LINE_PLAN or self.combined.isChecked())

    def import_file(self, detail):
        path, _ = QFileDialog.getOpenFileName(self, '打开门店执行明细' if detail else '打开纯商品清单',
                                               '', '导入文件 (*.xlsx *.csv)')
        if not path:
            return
        mode=self.import_mode()
        daily=mode==plans.LINE_PLAN or self.combined.isChecked()
        def parse(source, progress, cancel):
            progress('核对表头、编码和数量')
            return targets.read_import(source, detail=detail, mode=mode,daily=daily)
        try:
            rows = run(self, parse, (path,), '读取导入文件')
            self.apply_import(rows, detail, path)
        except Exception as exc:
            self.error.setText(str(exc))

    def paste_codes(self):
        dialog = QDialog(self)
        dialog.setWindowTitle('粘贴商品编码')
        root = QVBoxLayout(dialog)
        edit = named(QPlainTextEdit(), '商品编码，每行一款')
        root.addWidget(QLabel('输入商品编码，每行一款。'))
        root.addWidget(edit)
        root.addWidget(button('核对商品编码', dialog.accept, True))
        root.addWidget(button('取消', dialog.reject))
        if dialog.exec():
            rows = [{'sku': s, 'source_row': i} for i, s in enumerate(
                re.split(r'[\s,，]+', edit.toPlainText().strip()), 1) if s]
            if rows:
                self.apply_import(rows, False, '粘贴内容')

    def apply_import(self, rows, detail, source):
        mode=self.import_mode()
        daily=mode==plans.LINE_PLAN or self.combined.isChecked()
        targets.import_review(rows, detail=detail, stores=self.catalog.stores, products=self.catalog.products,
                              restricted=self.catalog.restricted)
        comparisons = []
        compared = set()
        edited_rows={key:r for key,r,_ in self.review_rows} if detail and mode==plans.LINE_PLAN else {}
        for row in rows:
            if detail and 'error' not in row:
                try:
                    warehouse, item = self.catalog.supply(row['store'], row['sku'], row.get('warehouse'))
                    previous = self.details.get((row['store'], row['sku']), {})
                    if ('id' in previous and warehouse != previous['warehouse'] and
                            not self.allow_warehouse_revision):
                        raise ValueError('本行已发布，须保留原供货仓')
                    if (mode==plans.LINE_PLAN and 'id' in previous and not self.allow_warehouse_revision
                            and bool(previous['auto_warehouse']) != (not row.get('warehouse'))):
                        raise ValueError('已发布行须保留原供货方式。随日常的行请留空，指定仓的行请填原仓')
                    if not daily and item.get('商品单位') and item['商品单位'] != row['unit']:
                        raise ValueError('库存单位与供货仓档案不一致')
                except ValueError as exc:
                    row['error'] = str(exc)
                    continue
                key = row['store'],row['sku']
                previous = self.details.get(key)
                if mode==plans.LINE_PLAN:
                    edits=self.line_edits.get((key,mode))
                    if edits:
                        previous=edited_rows.get(key,previous)
                        if previous:
                            previous=dict(previous,goal_type=edits.get(3,previous['goal_type']),
                                target=edits.get(4,previous['target']) if edits.get(0,True) else '0')
                if previous and not row.get('duplicate'):
                    fields = ('target', 'goal_type', 'warehouse', *targets.BINDINGS.values())
                    if not daily:fields+=('unit',)
                    if all(row.get(field) == previous.get(field) for field in fields):
                        row['duplicate'] = True
                    else:
                        row['conflict'] = '与已采用的逐店目标不同，请明确选择'
                        if key not in compared:
                            comparisons.append({**previous,'previous':True,'conflict':'已采用的目标，保持原记录'})
                            compared.add(key)
        dialog = ImportReview(self, source, rows+comparisons, daily=daily, detail=detail,
                              catalog=self.catalog if mode==plans.LINE_PLAN else None)
        if not dialog.exec():
            return
        if detail:
            for row in dialog.chosen:
                if row.get('previous'):
                    continue
                key = row['store'],row['sku']
                previous = self.details.get(key, {})
                clean = {k: v for k, v in row.items() if k not in ('conflict','duplicate','error')}
                if 'id' in previous:
                    clean = {**previous, **clean}
                    if self.allow_warehouse_revision:
                        clean = self.catalog.target(dict(clean, warehouse=row.get('warehouse')), {}, daily=True)
                self.line_edits.pop((key,mode), None)
                clean['source_file'] = source
                self.details[key] = clean
            if mode!=plans.LINE_PLAN:self.mode.setEnabled(False)
            self.store_picker.select(row['store'] for row in dialog.chosen)
        else:
            if not self.product_picker.keys:
                self.refresh_products()
            if mode==plans.LINE_PLAN:self.product_picker.import_defaults(dialog.chosen)
            self.product_picker.select(row['sku'] for row in dialog.chosen)
        self.detail_summary.setText(f'已导入逐店目标 {len(self.details)} 行')
        self.error.setText(f'已采用 {len(dialog.chosen)} 行')
        if mode!=plans.LINE_PLAN and detail and self.pages.currentIndex() == 0 and self.name.text().strip():
            self.show_step(1)

    def load_original(self, data):
        self.name.setText(data['title'])
        self.mode.setCurrentText(data['mode'])
        self.mode.setEnabled(False)
        self.strategy.setCurrentText(data['strategy'])
        self.maintain.setChecked(data.get('maintain', False))
        self.require_reply.setChecked(data.get('require_confirmation', False))
        if data.get('plan') and data.get('execution')!='daily':
            self.combined.setEnabled(True)
            self.combined.setChecked(False)
        self.additional.setChecked(data.get('additional',False))
        self.k.setValue(data.get('k', 1))
        self.start.setDateTime(QDateTime.fromString(data['start'][:19], Qt.DateFormat.ISODate))
        self.end.setDateTime(QDateTime.fromString(data['end'][:19], Qt.DateFormat.ISODate))
        self.daily.setTime(QTime.fromString(data.get('observation_time','09:00'), 'HH:mm'))
        scope = data.get('scope_filter') or {}
        self.quota.setText(str(scope.get('quota', '')))
        for row in data['lines']:
            self.details[row['store'], row['sku']] = dict(row)
            if row['store'] not in self.catalog.stores:
                self.catalog.stores[row['store']] = {'name':row['store']}
        self.refresh_stores()
        self.store_picker.select(data['stores'])

    def review(self):
        shops = self.store_picker.checked
        qty = (text(number(self.quantity.text(), targets.quantity_label(self.mode.currentText())))
               if self.product_picker.checked else '0')
        shared = {(store, sku): {'store':store, 'sku':sku, 'target':qty}
                  for store in shops for sku in self.product_picker.checked}
        rows = {**shared, **{key: row for key, row in self.details.items() if key[0] in shops}}
        scopes = {wh:{k:f.text().strip() for k,f in fields.items()} for wh,fields in self.scopes.items()}
        self.review_rows = []
        self.review_note.setText(f'已选 {len(shops)} 家门店 · 共 {len(rows)} 条候选目标。可调整单行数量或勾选范围。')
        daily=self.combined.isChecked()
        if daily:self.review_note.setText(self.review_note.text()+'数量按 SKU 最小单位计算。')
        self.grid.setHorizontalHeaderItem(4, QTableWidgetItem('商品名称' if daily else '单位'))
        self.grid.setHorizontalHeaderItem(5, QTableWidgetItem(targets.quantity_label(self.mode.currentText())))
        with QSignalBlocker(self.grid):
            self.grid.setRowCount(len(rows))
            for i, (key, source) in enumerate(rows.items()):
                row = dict(source)
                key_mode = (key, self.mode.currentText())
                checked, edited = self.line_edits.get(key_mode, (True, row['target']))
                row['target'] = edited
                reason = ''
                try:
                    if 'id' not in row:
                        row['source_row'] = row.get('source_row') or i+1
                        if not daily and self.default_unit is not None and self.default_unit.text().strip() and not row.get('unit'):
                            _,item=self.catalog.supply(row['store'],row['sku'],row.get('warehouse'))
                            if not item.get('商品单位'):row['unit']=self.default_unit.text().strip()
                        row = self.catalog.target(row, scopes, daily=self.combined.isChecked())
                        row['id'] = plans.uid('policy-target', *key)
                except ValueError as exc:
                    reason = str(exc)
                self.review_rows.append((key_mode, row, reason))
                tick = QTableWidgetItem()
                tick.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
                tick.setData(Qt.ItemDataRole.AccessibleTextRole, '采用 '+ ' '.join(key))
                self.grid.setItem(i, 0, tick)
                wh='随日常' if row.get('auto_warehouse') else row.get('warehouse')
                item=self.catalog.products.get(key[1],{}).get(row.get('warehouse'),{})
                description=item.get('商品名称') if daily else row.get('unit')
                for j, value in enumerate((*key, wh, description, row['target'], reason or '可采用'),1):
                    item = QTableWidgetItem(str(value or ''))
                    if j != 5:
                        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    self.grid.setItem(i, j, item)

    def change_target(self, item):
        row = item.row()
        if item.column() in (0, 5) and row < len(self.review_rows):
            key, _, _ = self.review_rows[row]
            enabled = self.grid.item(row, 0).checkState() == Qt.CheckState.Checked
            self.line_edits[key] = (enabled, self.grid.item(row, 5).text())

    def publish(self):
        result = []
        for i, (_, row, problem) in enumerate(self.review_rows):
            if self.grid.item(i, 0).checkState() == Qt.CheckState.Unchecked:
                continue
            if problem:
                if self.grid.isRowHidden(i): self.legacy_query.clear()
                self.grid.setCurrentCell(i, 6)
                self.grid.setFocus()
                raise ValueError(f'{row["store"]}／{row["sku"]}：{problem}')
            result.append({**row, 'target':text(number(self.grid.item(i, 5).text(),'目标数量'))})
        if not result:
            raise ValueError('请至少采用一条政策目标')
        if self.original:
            active = {row['id'] for row in result}
            result += [{**row,'target':'0'} for row in self.original['lines'] if row['id'] not in active]
        mode = self.mode.currentText()
        value = dict(kind='policy', title=self.name.text(), mode=mode, stores=list(dict.fromkeys(r['store'] for r in result)),
                     lines=result, strategy=self.strategy.currentText(), k=self.k.value(),
                     maintain=self.maintain.isEnabled() and self.maintain.isChecked(),
                     observation_time=self.daily.time().toString('HH:mm'),
                     require_confirmation=self.require_reply.isChecked(),
                     execution='daily' if self.combined.isChecked() else None,
                     additional=self.additional.isEnabled() and self.additional.isChecked(),
                     start=self.start.dateTime().toString('yyyy-MM-ddTHH:mm:ss'),
                     end=self.end.dateTime().toString('yyyy-MM-ddTHH:mm:ss'), policy_editor=True)
        if self.quota.text().strip():
            value['quota'] = self.quota.text()
        plans.normalize(value)
        plans.required(self.reason.text(), '发布或修订依据')
        self.value = value
        self.accept()


class ImportReview(QDialog):
    def __init__(self, parent, source, rows, *, daily=True, detail=True,catalog=None):
        super().__init__(parent)
        self.rows = rows
        self.chosen = []
        self.setWindowTitle('核对导入范围')
        fit_window(self, 1000, 620)
        focus_outline(self)
        root = QVBoxLayout(self)
        counts = Counter('待核' if r.get('error') or r.get('conflict') else '重复' if r.get('duplicate') else '可加入' for r in rows)
        root.addWidget(QLabel(f'{source} · {len(rows)} 行 · 可加入 {counts["可加入"]} · 重复 {counts["重复"]} · 待核 {counts["待核"]}'))
        self.table = named(QTableWidget(len(rows), 8 if catalog else 7), '导入原表行核对')
        if daily and detail:
            root.addWidget(QLabel('数量按 SKU 最小单位读取。旧表中的单位列不参与换算，请核对数量后加入。'))
        self.table.setHorizontalHeaderLabels(('加入','原表行','门店','商品 / SKU' if catalog else '商品编码',
            '供货仓' if daily else '库存单位',*(('目标类型',) if catalog else ()),
            '每店默认数量' if catalog and not detail else '目标数量','原因'))
        if catalog and not detail:
            root.addWidget(QLabel('加入后更新所选商品的每店默认值。已单独修改的逐店目标保留。'))
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        readable_table(self.table)
        for i, row in enumerate(rows):
            ready = not any(row.get(key) for key in ('error','duplicate','conflict'))
            item = QTableWidgetItem()
            item.setCheckState(Qt.CheckState.Checked if ready else Qt.CheckState.Unchecked)
            item.setData(Qt.ItemDataRole.AccessibleTextRole, '采用已留存的目标' if row.get('previous') else f'选择原表第 {row["source_row"]} 行')
            if row.get('error') or row.get('duplicate'):
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
            self.table.setItem(i, 0, item)
            reason = row.get('error') or row.get('conflict') or ('重复行' if row.get('duplicate') else '可加入')
            warehouse='随日常' if row.get('auto_warehouse') else row.get('warehouse') or '随日常'
            store,sku=row.get('store'),row.get('sku')
            if catalog:
                if store:store=(catalog.stores.get(store,{}).get('name') or '名称待核')+' · '+store
                if sku:
                    variants=catalog.products.get(sku,{})
                    item=variants.get(warehouse) or next(iter(variants.values()),{})
                    sku=(item.get('商品名称') or '名称待核')+' · '+sku
            for j, value in enumerate((f'已采用 · {row["source_row"]}' if row.get('previous') else row['source_row'], store,sku,
                    warehouse if daily else row.get('unit'),*((row.get('goal_type'),) if catalog else ()),row.get('target'), reason),1):
                cell=QTableWidgetItem(str(value or ''))
                cell.setToolTip(cell.text())
                self.table.setItem(i,j,cell)
        if catalog:
            self.table.setColumnWidth(2,200)
            self.table.setColumnWidth(3,230)
        self.table.horizontalHeader().setStretchLastSection(True)
        from joined_filter_ui import readonly_table
        self.import_query=readonly_table('policy.import.'+str(self.table.columnCount())+str(daily),
            self,root,self.table,[self.table.horizontalHeaderItem(i).text() for i in range(self.table.columnCount())],
            skip=(0,),scope='仅查原表 · 加入全表勾选，含筛选外')
        root.addWidget(self.table, 1)
        self.message = named(QLabel(), '导入选择问题')
        root.addWidget(self.message)
        actions = QHBoxLayout()
        actions.addWidget(button('取消', self.reject))
        actions.addWidget(button('加入所选行', self.finish, True))
        root.addLayout(actions)

    def finish(self):
        selected = []
        keys = set()
        for i, row in enumerate(self.rows):
            if self.table.item(i,0).checkState() != Qt.CheckState.Checked:
                continue
            key = (row.get('store'), row['sku'])
            if key in keys:
                self.table.setCurrentCell(i,0)
                self.table.setFocus()
                alert(self.message,'同一门店商品有多条冲突，请只选择一个原表行')
                return
            keys.add(key)
            selected.append(row)
        if not selected:
            alert(self.message,'请选择至少一条可加入的原表行')
            return
        self.chosen = selected
        self.accept()
