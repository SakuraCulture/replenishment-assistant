"""Optional effective dates and the explicit multi-store configuration dialog."""
from collections.abc import Sequence

from PySide6.QtCore import QDate, Signal
from PySide6.QtWidgets import QCheckBox, QDateEdit, QDialog, QFormLayout, QLineEdit, QMessageBox, QVBoxLayout, QWidget

from configuration_ui import Board, fit_dialog, heading
from daily_desk import Brief, row
from policy_editor_ui import Picker as StoreList
from product_bounds_ui import FIELDS, batch_bounds, display, edit_value
from product_catalog_filters import combo, fill
from product_catalog_picker import EditableRows, Picker, configure_edits
from product_catalog_ui import Pager
from ui_controls import button, label

AUTO = 'keep'
PERIODS = (('按原有效期；新策略立即长期有效', AUTO), ('立即生效 · 长期有效','long'),
           ('立即生效 · 指定截止日期','end'), ('指定日期开始 · 长期有效','start'),
           ('指定日期开始 · 指定截止日期','range'))


def time_text(start, end):
    return f'{start} 至 {end}（含）' if end else f'{start} 起长期有效'


class Effective(QWidget):
    changed = Signal()

    def __init__(self, day, *, preserve=True, overlay=True, parent=None):
        super().__init__(parent)
        self.day = day
        self.prefers_preserve = preserve
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0,0,0,0)
        layout.setSpacing(4)
        self.advanced = button('高级生效设置', self.toggle)
        self.advanced.setCheckable(True)
        self.tip = Brief('保留原策略日期；新增默认立即生效、长期有效' if preserve else '默认立即生效、长期有效')
        period_bar = row(self.advanced)
        period_bar.addWidget(self.tip, 1)
        layout.addLayout(period_bar)
        self.extras = QWidget()
        layout.addWidget(self.extras)
        form = QFormLayout(self.extras)
        form.setContentsMargins(0,0,0,2)
        self.mode = combo(PERIODS if preserve else PERIODS[1:])
        self.mode.setObjectName('productStrategyEffectiveMode')
        form.addRow('生效方式', self.mode)
        self.start = self.date(day)
        self.end = self.date(day)
        form.addRow('开始日期', self.start)
        form.addRow('截止日期（含当日）', self.end)
        self.name = QLineEdit()
        self.name.setMaxLength(100)
        self.name.setPlaceholderText('留空使用原名称或由系统生成')
        form.addRow('策略名称（可选）', self.name)
        self.overlay = QCheckBox('新增临时策略，保留原策略')
        self.overlay.setVisible(overlay)
        if overlay:
            form.addRow(self.overlay)
            form.addRow(Brief('重叠上限取小。需要临时放宽时，将原上限和恢复上限按互不重叠的日期段维护，再添加临时上限。'))
        self.has_overlay = overlay
        self.extras.hide()
        self.mode.currentIndexChanged.connect(self.show_dates)
        self.overlay.toggled.connect(self.overlay_changed)
        self.show_dates()

    @staticmethod
    def date(day):
        value = QDate.fromString(day, 'yyyy-MM-dd')
        editor = QDateEdit(value)
        editor.setDisplayFormat('yyyy-MM-dd')
        editor.setCalendarPopup(True)
        return editor

    def toggle(self, *_):
        self.extras.setVisible(self.advanced.isChecked())

    def overlay_changed(self, checked):
        if checked and self.mode.currentData() not in ('end','range'):
            self.mode.setCurrentIndex(self.mode.findData('end'))
        self.show_dates()

    def show_dates(self, *_):
        mode = self.mode.currentData()
        form = self.extras.layout()
        form.setRowVisible(self.start, mode in ('start','range'))
        form.setRowVisible(self.end, mode in ('end','range'))
        self.tip.update_text(dict((value, title) for title,value in PERIODS)[mode])
        self.changed.emit()

    def values(self):
        if not self.advanced.isChecked():
            return {}, False
        mode = self.mode.currentData()
        overlay = self.has_overlay and self.overlay.isChecked()
        if overlay and mode not in ('end','range'):
            raise ValueError('新增临时策略需指定截止日期')
        out = {}
        if mode != AUTO:
            out['start'] = self.start.date().toString('yyyy-MM-dd') if mode in ('start','range') else self.day
            out['end'] = self.end.date().toString('yyyy-MM-dd') if mode in ('end','range') else None
            if out['end'] and out['end'] < out['start']:
                raise ValueError('截止日期须等于或晚于生效日期')
        if self.name.text().strip():
            out['name'] = self.name.text().strip()
        return out, overlay

    def set_day(self, day):
        if day != self.day:
            for editor in (self.start,self.end):
                if editor.date().toString('yyyy-MM-dd') == self.day:
                    editor.setDate(QDate.fromString(day,'yyyy-MM-dd'))
            self.day = day

    def reset(self):
        self.mode.setCurrentIndex(0)
        self.overlay.setChecked(False)
        self.name.clear()
        self.advanced.setChecked(False)
        self.toggle()


class StorePicker(QDialog):
    def __init__(self, parent, stores, *, preselected=()):
        super().__init__(parent)
        self.setWindowTitle('选择门店')
        self.result_values = ()
        layout = QVBoxLayout(self)
        self.picker = StoreList('门店', ('门店名称','门店编码','省市','店型','经营状态'), self)
        self.picker.set_rows([(code, (p.get('name', code), code, ' / '.join(filter(None, (
            p.get('province'),p.get('city')))), p.get('store_type') or '—', p.get('status') or '—'))
            for code,p in stores.items()])
        self.picker.select(preselected)
        layout.addWidget(self.picker, 1)
        layout.addLayout(row(None, button('确认选择',self.apply,True)))
        fit_dialog(self, 1080, 690)

    def apply(self):
        self.result_values = tuple(self.picker.checked)
        if self.result_values:
            self.accept()


class CombinationRows(Sequence):
    def __init__(self, stores, products):
        self.stores, self.products = stores, products

    def __len__(self):
        return len(self.stores) * len(self.products)

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(len(self)))]
        if not 0 <= index < len(self):
            raise IndexError
        group, sku = divmod(index, len(self.products))
        return self.stores[group], self.products[sku]


def special_requests(stores, products, mode, values, default, rules, reason, overlay, progress, cancel):
    from runtime_support import checkpoint
    from product_strategies import has_bounds
    if not isinstance(default, dict):
        default = {'minimum': default} if default else {}
    rows = []
    for idx, (store, sku) in enumerate(CombinationRows(stores, products)):
        if idx % 256 == 0:
            checkpoint(cancel)
        key = {'store':store, 'sku':sku, 'pair':(store,sku)}.get(mode)
        specific = values.get(key, {})
        if not isinstance(specific, dict):
            specific = {'minimum': specific}
        quantities = {**default, **specific}
        edits = {field:edit_value(quantities[field], title) for field,title in FIELDS if quantities.get(field)}
        if not edits or (overlay and not has_bounds(edits)):
            raise ValueError(f'请明确本组合要设置或清除的库存限制 · {store} / {sku}')
        request = {'store':store, 'sku':sku, **edits, 'reason':reason, **rules}
        if not overlay:
            request['import_match'] = '自动'
        rows.append(request)
    return rows


class SpecialEditor(QDialog):
    def __init__(self, owner, preselected=()):
        super().__init__(owner)
        self.owner = owner
        self.stores = tuple(preselected)
        self.products = ()
        self.values = {name:{} for name in ('store','sku','pair')}
        self.rules, self.overlay = {}, False
        self.setWindowTitle('商品经营策略 · 批量专项配置')
        self.setObjectName('productStrategySpecial')
        layout = QVBoxLayout(self)
        self.note = Brief()
        heading(layout, '批量专项配置', (button('导入 Excel', self.import_book),))
        self.store_button = button('选择门店', self.choose_stores)
        self.product_button = button('选择商品', self.choose_products)
        pick = row(self.store_button, self.product_button)
        pick.addWidget(self.note,1)
        layout.addLayout(pick)
        self.reason = QLineEdit()
        self.reason.setMaxLength(200)
        self.reason.setPlaceholderText('经营原因')
        self.default = QLineEdit()
        self.default.setPlaceholderText('统一下限')
        self.default_maximum = QLineEdit()
        self.default_maximum.setPlaceholderText('统一上限')
        self.default_maximum.setObjectName('productSpecialMaximum')
        self.mode = combo((('统一设量','uniform'),('按门店设量','store'),('按商品设量','sku'),('逐组合独立设量','pair')))
        self.mode.currentIndexChanged.connect(self.render)
        layout.addLayout(row(self.mode, self.default, self.default_maximum, self.reason, button('批量设置上下限', self.uniform)))
        layout.addWidget(Brief('逐项留空沿用统一设置。统一设置留空保留原值，输入「清除」移除该项限制。'))
        self.period = Effective(owner.day, preserve=True, overlay=True)
        layout.addWidget(self.period)
        columns = (('name','指定门店／商品',300),('unit','库存单位',114),('amount','指定下限',128),
                   ('maximum','指定上限',128))
        self.board = Board(self,'productSpecial','专项设量',columns,selectable=False,model_factory=EditableRows)
        configure_edits(self.board, 2, 3)
        self.board.model.field_edited.connect(self.changed)
        layout.addWidget(self.board, 1)
        self.pages = Pager()
        self.pages.moved.connect(self.render)
        self.confirm = button('核对差异', self.apply, True)
        layout.addLayout(row(self.pages,None, button('取消',self.reject),self.confirm))
        self.render()
        fit_dialog(self, 1120, 720)

    def choose_stores(self):
        picker = StorePicker(self, self.owner.stores, preselected=self.stores)
        if picker.exec() == QDialog.DialogCode.Accepted:
            self.stores = picker.result_values
            self.pages.index = 0
            self.render()

    def choose_products(self):
        picker = Picker(self, self.owner.host, quantities=dict.fromkeys(self.products, ''))
        if picker.exec() == QDialog.DialogCode.Accepted:
            self.products = tuple(picker.result_values)
            self.pages.index = 0
            self.render()

    def import_book(self):
        self.owner.perform(self.owner.import_book)

    def changed(self, key, column, value):
        group = self.values[self.mode.currentData()]
        field = FIELDS[column-2][0]
        edits = group.setdefault(key, {})
        if value:
            edits[field] = value
        else:
            edits.pop(field, None)
        if not edits:
            group.pop(key, None)

    def defaults(self):
        return {'minimum':self.default.text().strip(), 'maximum':self.default_maximum.text().strip()}

    def uniform(self):
        count = len(CombinationRows(self.stores,self.products))
        changes = batch_bounds(self, count)
        if not changes:
            return
        for field, editor in (('minimum',self.default), ('maximum',self.default_maximum)):
            if field in changes:
                editor.setText(display(changes[field]))
                for edits in self.values.get(self.mode.currentData(), {}).values():
                    edits.pop(field, None)
        self.render()

    def render(self, *_):
        scope = CombinationRows(self.stores,self.products)
        self.note.update_text(f'{len(self.stores):,} 家门店 · {len(self.products):,} 款 · {len(scope):,} 个组合')
        mode = self.mode.currentData()
        keys = {'store': self.stores, 'sku':self.products, 'pair':scope}.get(mode, ())
        self.pages.total(len(keys))
        catalog = self.owner.manager.data
        rows = []
        for key in self.pages.subset(keys):
            store = key[0] if mode=='pair' else key if mode=='store' else ''
            sku = key[1] if mode=='pair' else key if mode=='sku' else ''
            info = catalog.products.get(sku) if catalog and sku else None
            name = ' / '.join(filter(None, (self.owner.stores.get(store, {}).get('name',store),
                                            info.name if info else sku)))
            edits = self.values.get(mode, {}).get(key, {})
            rows.append((key, (name, (info.unit or '待核') if info else '',
                               edits.get('minimum', ''), edits.get('maximum', ''))))
        self.board.model.editable = {key for key,_ in rows}
        self.board.replace(rows)
        self.confirm.setEnabled(bool(scope))

    def apply(self):
        try:
            self.rules, self.overlay = self.period.values()
            if not self.reason.text().strip():
                raise ValueError('请填写经营原因')
        except ValueError as exc:
            QMessageBox.warning(self,'专项配置待核',str(exc))
        else:
            self.accept()
