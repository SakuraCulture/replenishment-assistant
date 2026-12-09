"""Single-store detail using the existing owners of each configuration value."""
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QDialog, QHBoxLayout, QMessageBox, QVBoxLayout, QWidget

from business_ui import grid
from configuration_actions import configuration_history, full_strategy, parameter_files
from configuration_data import budget, effective, preset_caption, shown, store_context, strategy_summary
from configuration_history_ui import EventPage
from configuration_ui import Tabs, fit_dialog, heading
from daily_desk import menu_button
from parameter_maintenance import mapping_snapshot
from store_profile_dialogs import as_text, history
from store_profiles import FIELDS, missing
from ui_controls import button, label


class StoreDetail(QDialog):
    def __init__(self, page, code):
        super().__init__(page)
        self.page, self.host, self.code = page, page.host, code
        self.setObjectName('storeCompleteProfile')
        self.setWindowTitle('单店完整档案')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(8)
        self.profile = page.snapshot['profiles'][code]
        heading(layout, self.profile['name'], (button('关闭', self.reject),))
        self.identity = label('', 'muted')
        layout.addWidget(self.identity)
        self.tabs = Tabs(self, (
            ('经营档案', lambda: self.section('business')),
            ('供应关系', lambda: self.section('supply')),
            ('补货策略', lambda: self.section('strategy')),
            ('商品准入', lambda: self.section('admission')),
            ('履约资料', lambda: self.section('delivery')),
            ('变更历史', self.history_view),
        ))
        layout.addWidget(self.tabs, 1)
        self.refresh()
        fit_dialog(self, 1080, 700)

    def refresh(self):
        self.profile = self.page.snapshot['profiles'][self.code]
        self.identity.setText(' · '.join((self.code, shown(self.profile['store_type']),
                                         shown(self.profile['status']),
                                         '待完善' if missing(self.profile) else '档案完整')))
        for view in self.tabs.views.values():
            if isinstance(view, DetailSection):
                view.refresh()
        self.tabs.entered()

    def edit(self, action, *, reload=True):
        try:
            action()
            if reload:
                self.page.refresh()
                self.refresh()
        except Exception as exc:
            QMessageBox.warning(self, '单店档案待核', str(exc))

    def section(self, kind):
        return DetailSection(self, kind)

    def history_view(self):
        widget = QWidget(self)
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        row.addWidget(button('档案历史', lambda: history(self, self.page.repo, self.code)))
        row.addWidget(button('参数与供货变更', lambda: configuration_history(self, self.host, self.code)))
        row.addStretch()
        layout.addLayout(row)
        event_page = EventPage(widget, self.page.repo.path, 'admission', self.code)
        layout.addWidget(event_page, 1)
        widget.entered = event_page.entered
        return widget


class DetailSection(QWidget):
    def __init__(self, detail, kind):
        super().__init__(detail)
        self.detail, self.kind = detail, kind
        self.host, self.code = detail.host, detail.code
        from admission_ui import open_editor
        from jst_auto_order_ui import profiles
        from payment_shop_names_ui import open_names
        from store_supply_ui import edit_routes

        self.data_sources = {
            'business': self.business,
            'supply': self.supply,
            'strategy': self.strategy,
            'admission': self.admission,
            'delivery': self.delivery,
        }
        actions = {
            'business': [('编辑门店档案', lambda: detail.page._editor(detail.profile))],
            'supply': [('编辑主从仓与预算', lambda: edit_routes(self, self.host, [self.code],
                                                               detail.page.snapshot['configs']))],
            'strategy': [('编辑完整策略', lambda: full_strategy(self, self.host, self.code)),
                         ('维护商品经营策略', self.product_strategies),
                         ('查看本次已采用', lambda: full_strategy(self, self.host, self.code,
                                                                   readonly=True, current_only=True))],
            'admission': [('维护二类医疗资质', lambda: open_editor(self, self.host, self.code, section='qualification')),
                          ('查看及维护拒收', lambda: open_editor(self, self.host, self.code, section='refusals'))],
            'delivery': [('配送资料维护', lambda: profiles(self, self.host, focus=(self.code, '山东仓'))),
                         ('店铺名称维护', lambda: open_names(self, self.host, focus=self.code))],
        }
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.table, self.model = grid(self, ('资料项', '当前记录', '来源'),
                                      preferred_widths=(245, 360, 170))
        self.table.setObjectName('storeDetail'+kind)
        table_header = self.table.horizontalHeader()
        table_header.setStretchLastSection(True)
        layout.addWidget(self.table, 1)
        self.note = label('', 'muted')
        layout.addWidget(self.note)
        controls = QHBoxLayout()
        controls.addStretch()
        if kind == 'supply':
            controls.addWidget(menu_button('批量导入 / 模板', parameter_files(
                self, self.host, lambda: [self.code], detail.edit,
                kinds={'store_routes', 'store_budget'}, exports=False)))
        for title, action in actions[kind]:
            control = button(title, lambda checked=False, fn=action: self.detail.edit(fn), title == actions[kind][0][0])
            if title == '查看本次已采用':
                control.setVisible(self.code in self.host.store_widgets)
            controls.addWidget(control)
        layout.addLayout(controls)

    @property
    def record(self):
        return self.detail.page.snapshot['configs'].get(self.code) or {}

    def entered(self):
        self.refresh()

    def refresh(self):
        from sqlite3 import Error
        try:
            self.model.replace(self.data_sources[self.kind]())
            self.note.clear()
        except (OSError, ValueError, RuntimeError, Error) as exc:
            self.model.replace([])
            self.note.setText('资料待核 · '+str(exc))

    def business(self):
        profile = self.detail.profile
        rows = [(title, as_text(profile[key]), '门店档案') for key, title in FIELDS.items()]
        rows += [('模板参考SKU数', shown((profile['template'] or {}).get('reference')), '引用的经营模板版本'),
                 ('档案版本', f"V{profile['revision']:03d}", '门店档案'),
                 ('最后维护', shown(profile['operator'])+' · '+shown(profile['saved']), '门店档案')]
        return rows

    def supply(self):
        ui = self.record.get('ui', {})
        current = self.host.store_ui(self.code) if self.code in self.host.store_widgets else None
        rows = [('默认主仓', shown(ui.get('primary')), '门店默认'),
                ('默认从仓', ui.get('secondary') or '无从仓', '门店默认'),
                ('默认补货预算', budget(ui), '门店默认')]
        if current:
            rows.extend((('本次主仓', shown(current.get('primary')), '本次作业'),
                         ('本次从仓', current.get('secondary') or '无从仓', '本次作业'),
                         ('本次作业预算', budget(current), '本次作业')))
        return rows

    def product_strategies(self):
        from product_strategy_ui import open_for_store
        self.detail.accept()
        QTimer.singleShot(0, self.host, lambda: open_for_store(self.host, self.code))

    def strategy(self):
        from product_strategies import Repository, effective_rows, range_text
        from work_repository import today
        from store_defaults import fallback_preset
        preset = self.record.get('preset') or fallback_preset()
        result = [('参数方案', preset_caption(preset), '门店长期策略')]
        active_day = today()
        product_rules = Repository(self.detail.page.repo.path).list((self.code,), active_day)
        pairs = effective_rows(product_rules, active_day)
        result.append(('商品经营策略', f'{len(product_rules)} 条 · {len(pairs)} 款', active_day))
        for _, sku, bounds, rules in pairs:
            version = '、'.join(f"{rule['name']} V{rule['revision']:03d}" for rule in rules)
            units = {rule['unit'] for rule in rules}
            unit = rules[0]['unit'] if len(units) == 1 else '单位待核'
            value = f'下限／上限  {range_text(*bounds)}  {unit}'
            result.append((f"{rules[0]['product']}（{sku}）", value, version))
        try:
            active = effective(preset, mapping_snapshot(self.detail.page.repo.path))
            result.extend((field, value, '门店长期策略') for field, value in strategy_summary(active['config']))
        except ValueError as exc:
            result.append(('有效值待核', str(exc), '分类映射'))
        return result

    def admission(self):
        context = self.detail.page.context(self.code)
        record = context['qualification']
        return [('二类医疗资质', context['qualification_state'], '门店准入'),
                ('核验状态', record.get('state', '未登记'), '门店准入'),
                ('核验人', shown(record.get('reviewer')), '门店准入'),
                ('核验日期', shown(record.get('verified_on')), '门店准入'),
                ('有效截止', shown(record.get('expires')), '门店准入'),
                ('当前拒收', f"{context['refusals']} 款", '门店准入')]

    def delivery(self):
        from jst_auto_order_template import CONTACT
        snapshot = self.detail.page.snapshot
        context = self.detail.page.context(self.code)
        rows = [('翱象目录门店编码', self.code if self.code in snapshot['directory'] else '目录待核', '翱象门店目录'),
                ('翱象目录名称', shown(snapshot['directory'].get(self.code)), '翱象门店目录')]
        for warehouse, record in context['shipping'].items():
            rows.append((warehouse+' · 聚水潭店铺名称',
                         context['shop_error'] or shown(context['names'].get(warehouse)), '聚水潭店铺名称维护'))
            values = (record or {}).get('values', {})
            rows.extend((warehouse+' · '+title, shown(values.get(key)), '分仓配送资料')
                        for key, (_, title) in CONTACT.items())
        return rows
