"""Single-store detail using the existing owners of each configuration value."""
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QDialog, QHBoxLayout, QMessageBox, QVBoxLayout, QWidget

from business_ui import grid
from configuration_actions import configuration_history, full_strategy, parameter_files
from configuration_data import budget, cycle, delivery_status, effective, preset_caption, shown, source, strategy_summary
from configuration_history_ui import EventPage
from configuration_ui import Tabs, fit_dialog, heading, panel
from console_layout import ResponsiveGrid
from daily_desk import menu_button
from parameter_maintenance import mapping_snapshot
from store_profile_dialogs import as_text, history, origin_caption
from store_profiles import FIELDS, TARGETS, missing, target_origins
from store_profile_query import schedule_label
from ui_controls import button, label


class DeliverySummary(ResponsiveGrid):
    """Keep saved data status independent of the three maintenance actions."""
    warehouses = ('河北仓', '山东仓')

    def __init__(self):
        states = {}
        cards = []
        for warehouse in self.warehouses:
            card, layout = panel((12, 7, 12, 7))
            row = QHBoxLayout()
            row.addWidget(label(warehouse, 'consoleRowTitle'))
            row.addSpacing(10)
            for field in ('配送资料', '店铺名称'):
                row.addWidget(label(field, 'muted'))
                state = label('')
                state.setAccessibleName(warehouse + field)
                states[warehouse, field] = state
                row.addWidget(state)
                row.addStretch()
            layout.addLayout(row)
            cards.append(card)
        super().__init__(cards, 2, 410)
        self.states = states

    def display(self, warehouse, delivery, shop):
        for field, text in (('配送资料', delivery), ('店铺名称', shop)):
            state = self.states[warehouse, field]
            state.setText(text)
            color = '#176C63' if text == '已完善' else '#875811'
            state.setStyleSheet(f'color:{color};font-weight:600;')


class StoreDetail(QDialog):
    def __init__(self, page, code):
        super().__init__(page)
        self.page, self.host, self.code = page, page.host, code
        self.setObjectName('storeCompleteProfile')
        self.setWindowTitle('单店完整档案')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(8)
        self.profile = self.profile_row()
        actions = []
        if self.profile['status'] == '筹备中':
            actions.append(button('进入新店开业', lambda: self.leave(lambda: self.page.open_opening(self.code))))
        actions.append(button('关闭', self.reject))
        heading(layout, self.profile['name'], actions)
        self.identity = label('', 'muted')
        layout.addWidget(self.identity)
        self.tabs = Tabs(self, (
            ('经营档案', lambda: self.section('business')),
            ('供应关系', lambda: self.section('supply')),
            ('补货配置', lambda: self.section('strategy')),
            ('商品经营与准入', lambda: self.section('admission')),
            ('履约资料', lambda: self.section('delivery')),
            ('变更历史', self.history_view),
        ))
        layout.addWidget(self.tabs, 1)
        self.refresh()
        fit_dialog(self, 1080, 700)

    def refresh(self):
        self.profile = self.profile_row()
        record = self.page.directory_rows[self.code]
        state = record['identity_error'] or record['identity_state']
        self.identity.setWordWrap(True)
        self.identity.setText(' · '.join((self.code, state, self.profile.get('status') or '经营状态未确认',
                    '经营档案待完善' if missing(self.profile) else '经营档案完整',
                    self.page.parameter_state(self.code),f"关联计划 {len(record['plan_names'])} 个")))
        for view in self.tabs.views.values():
            if isinstance(view, DetailSection):
                view.refresh()
        self.tabs.entered()

    def profile_row(self):
        if self.code in self.page.snapshot['profiles']:
            return self.page.snapshot['profiles'][self.code]
        return {**self.page.directory_rows[self.code], 'revision':0, 'saved':'', 'operator':''}

    def edit_profile(self):
        if self.profile['revision']:
            self.page._editor(self.profile)
        else:
            self.page._editor(seed=self.page.snapshot['directory_items'][self.code], mode='create')

    def orders(self):
        from business_ui import run
        from interaction_ui import show_rows
        from lifecycle_home import read
        request = dict(order_kind='all',all_records=True,platform_tracking=True,
                       _profile_store=self.code,_fulfillment=True)
        result = run(self,read,(self.page.repo.path,self.host.history_reader.cache,request),'读取本店订单及履约记录')
        rows = []
        for value in result['records']:
            if value['store'] != self.code:
                raise ValueError('门店与单据编码不一致，请核对原单')
            refs = value.get('platform_tracking',{})
            health = value.get('health',{})
            rows.append((value['day'], value['number'], value['name'], value['warehouse'],
                         value['status'], '有有效记录' if health.get('payment') else '待核或无记录',
                         '、'.join(refs.get('ax_numbers',())) or '—',
                         '已登记' if health.get('receipt') else (value.get('receipt_progress') or {}).get('label','—')))
        show_rows(self,'本店订单与履约进度',('业务日','仓单号','签发时名称','仓','当前状态','付款记录',
                  '翱象采购单号','实收记录'),rows,f'门店 {self.code} · 共 {len(rows)} 张仓单 · 仅查询本机留存记录')

    def leave(self, action):
        self.accept()
        QTimer.singleShot(0, self.host, action)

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
            'business': [('编辑门店档案', detail.edit_profile),
                         ('查看商品经营策略', self.product_strategies), ('订单与履约进度', detail.orders)],
            'supply': [('编辑主从仓与预算', lambda: edit_routes(self, self.host, [self.code],
                                                               detail.page.snapshot['configs']))],
            'strategy': [('编辑完整策略', lambda: full_strategy(self, self.host, self.code)),
                         ('定位补货策略中心', self.strategy_center),
                         ('查看补货计划库', self.plans),
                         ('查看本次已采用', lambda: full_strategy(self, self.host, self.code,
                                                                   readonly=True, current_only=True))],
            'admission': [('维护商品经营策略', self.product_strategies),
                          ('维护二类医疗资质', lambda: open_editor(self, self.host, self.code, section='qualification')),
                          ('查看及维护拒收', lambda: open_editor(self, self.host, self.code, section='refusals'))],
            'delivery': [('河北仓配送资料', lambda: profiles(self, self.host, focus=(self.code, '河北仓'))),
                         ('山东仓配送资料', lambda: profiles(self, self.host, focus=(self.code, '山东仓'))),
                         ('店铺名称维护', lambda: open_names(self, self.host, focus=self.code))],
        }
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        if kind == 'delivery':
            self.summary = DeliverySummary()
            layout.addWidget(self.summary)
        headers, widths = (('资料项', '当前模板参考', '门店实际目标或档案记录', '来源与状态'),
                           (190, 145, 255, 260)) if kind == 'business' else (
                               ('资料项', '当前记录', '来源'), (240, 360, 235))
        self.table, self.model = grid(self, headers, preferred_widths=widths)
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
            leaves = title in ('查看补货计划库', '维护商品经营策略', '定位补货策略中心', '查看商品经营策略')
            control = button(title, lambda checked=False, fn=action, close=leaves: self.detail.edit(fn, reload=not close),
                             primary=kind != 'delivery' and title == actions[kind][0][0])
            if title == '查看本次已采用':
                control.setVisible(self.code in self.host.store_widgets)
            if detail.page.directory_rows[self.code]['identity_error'] and title not in ('订单与履约进度','查看本次已采用'):
                control.setEnabled(False)
                control.setToolTip('请先核对企业与门店身份，保留原单据和资料')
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
            self.note.setText('仅检查本机资料，聚水潭店铺匹配情况以平台预览为准。' if self.kind == 'delivery' else '')
        except (OSError, ValueError, RuntimeError, Error) as exc:
            self.model.replace([])
            if self.kind == 'delivery':
                for warehouse in self.summary.warehouses:
                    self.summary.display(warehouse, '待核', '待核')
            self.note.setText('资料待核 · '+str(exc))

    def business(self):
        profile = self.detail.profile
        snapshot = self.detail.page.snapshot
        link = profile['template'] or {}
        template = snapshot['templates'].get(link.get('id'), link)
        origins = target_origins(profile)
        refs = snapshot['linked'].get(self.code,{})
        source = self.detail.page.context(self.code)
        rows = [('经营策略记录', '—', str(refs.get('商品经营策略',0))+' 条', '含停用及到期，生效范围见商品经营与准入'),
                ('本地订单','—',str(refs.get('历史订单',0))+' 单','原始订单及其仓单进度')]
        for warehouse, delivery in source['shipping'].items():
            shop = source['shop_errors'].get(warehouse) or ('已配置' if source['names'].get(warehouse) else '待补齐')
            rows.append((warehouse+'履约','—','配送'+delivery_status(delivery)+' · 店铺'+shop, '仅本仓下单前需核实'))
        for key, (title, field, unit) in TARGETS.items():
            value, reference = profile.get(key), template.get(field)
            origin = origins.get(key)
            state = (origin_caption(origin) if origin else
                     '已维护 · 来源未记录' if value is not None else '目标待设置')
            if value is not None and reference is not None and value != reference:
                state += ' · 与当前参考不同'
            rows.append((f'{title}（{unit}）', shown(reference), shown(value), state))
        rows.append(('经营参考模板', as_text(template) if template else '未设置', as_text(link) if link else '未设置',
                     '当前参考版本 / 档案引用版本'))
        item = snapshot['directory_items'].get(self.code, {})
        for key in ('name', 'province', 'city', 'district', 'store_type', 'status', 'opened'):
            rows.append((FIELDS[key], '—', shown(profile[key]),
                         f'翱象目录 · {item[key]}' if item.get(key) else '门店档案'))
        rows += [('目录身份', '—', '目录内' if item else '目录外待核' if snapshot['directory'] else '待有效目录核对',
                  '翱象门店目录'),
                 ('待完善字段', '—', '、'.join(FIELDS[key] for key in missing(profile)) or '已完善', '门店档案'),
                 ('档案版本', '—', f"V{profile['revision']:03d}" if profile['revision'] else '尚未建档', '门店档案'),
                 ('最后维护', '—', shown(profile['operator']), shown(profile['saved']))]
        return rows

    def supply(self):
        ui = self.record.get('ui', {})
        current = self.host.store_ui(self.code) if self.code in self.host.store_widgets else None
        rows = [('默认主仓', shown(ui.get('primary')), '门店默认'),
                ('默认从仓', ui.get('secondary') or '无从仓', '门店默认'),
                ('默认补货预算', budget(ui), '门店默认')]
        projection = self.detail.page.directory_rows[self.code]
        rows.append(('供货方式', projection['supply_state'], '门店默认主从仓'))
        schedule_error = self.detail.page.schedule_error
        rows.append(('补货定时频次', '待核' if schedule_error else projection['frequency'],
                     schedule_error or '已启用定时补货范围'))
        if ui.get('primary'):
            from store_defaults import fallback_preset
            preset = self.record.get('preset') or fallback_preset()
            active = effective(preset, mapping_snapshot(self.detail.page.repo.path))
            rows.extend((wh+' · 备货 + 到货周期', cycle(active['config'], wh), source(preset))
                        for wh in (ui.get('primary'), ui.get('secondary')) if wh)
        if current:
            rows.extend((('本次主仓', shown(current.get('primary')), '本次作业'),
                         ('本次从仓', current.get('secondary') or '无从仓', '本次作业'),
                         ('本次作业预算', budget(current), '本次作业')))
        return rows

    def product_strategies(self):
        from product_strategy_ui import open_for_store
        self.detail.leave(lambda: open_for_store(self.host, self.code))

    def plans(self):
        from configuration_home import open_view

        def locate():
            open_view(self.host, 'plans', '补货计划')
            page = self.host.configuration_scenes['plans'].tabs.views['补货计划']
            page.focus_store(self.code)

        self.detail.leave(locate)

    def strategy_center(self):
        from configuration_home import open_view

        def locate():
            open_view(self.host, 'parameters', '门店策略')
            page = self.host.configuration_scenes['parameters'].tabs.views['门店策略']
            page.clear_filters()
            page.search.setText(self.code)
            page.board.focus(self.code)

        self.detail.leave(locate)

    def strategy(self):
        from store_defaults import fallback_preset
        preset = self.record.get('preset') or fallback_preset()
        page = self.detail.page
        result = [('有效参数方案', preset_caption(preset), source(preset)),
                  ('默认补货预算', budget(self.record.get('ui', {})), '门店默认')]
        plans = [plan for plan in page.snapshot['plan_records'].values()
                 if any(member['code'] == self.code for member in plan['stores'])]
        from plan_parameters import describe
        for plan in plans:
            member = next(item for item in plan['stores'] if item['code']==self.code)
            selected = member.get('preset_id') or '沿用门店原选择'
            edits = describe(member)
            result.append(('关联补货计划', plan['name'], f"补货计划库 · V{plan['revision']:03d}"))
            result.append(('本计划参数来源', selected, edits or '无本计划单独调参'))
        if not plans:
            result.append(('关联补货计划', '未关联', '补货计划库'))
        for name, ident, when, at in dict.fromkeys(page.schedules.get(self.code, ())):
            plan = page.snapshot['plan_records'].get(ident, {})
            result.append(('定时执行 · ' + schedule_label(when, at), name,
                           plan.get('name', '依据定时任务留存范围')))
        if not page.schedules.get(self.code):
            result.append(('定时执行频次', '待核' if page.schedule_error else '未设置',
                           page.schedule_error or '已启用定时补货范围'))
        try:
            active = effective(preset, mapping_snapshot(self.detail.page.repo.path))
            result.extend((field, value, '门店长期策略') for field, value in strategy_summary(active['config']))
        except ValueError as exc:
            result.append(('有效值待核', str(exc), '分类映射'))
        return result

    def admission(self):
        from product_strategies import Repository, effective_rows, synopsis
        from work_repository import today

        context = self.detail.page.context(self.code)
        record = context['qualification']
        day = today()
        rules = Repository(self.detail.page.repo.path).list((self.code,), day)
        counts = synopsis({'items': {sku: policies for _, sku, _, policies in effective_rows(rules, day)}})
        # With no active SKU, synopsis has no per-bound counters. This tab is
        # also refreshed when the user returns from a delivery editor.
        rows = [(title, f"{counts[key] if counts['products'] else 0} 款", '当日生效商品经营策略') for key, title in (
            ('floor', '指定最低持有量'), ('ceiling', '指定最高持有量'), ('interval', '同时设置上下限'),
            ('stop', '停止新增补货'), ('waiting', '策略待核'))]
        all_rules = Repository(self.detail.page.repo.path).list((self.code,))
        rows.insert(0,('生效店品', f"{counts['products']} 款",day))
        rows.append(('已停用策略',str(sum(not r['enabled'] for r in all_rules))+' 条','不含已删除记录'))
        return rows + [('二类医疗资质', context['qualification_state'], '门店准入'),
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
            name = context['names'].get(warehouse)
            error = context['shop_errors'].get(warehouse)
            self.summary.display(warehouse, delivery_status(record),
                                 '待核' if error else '已完善' if name else '待补齐')
            rows.append((warehouse+' · 聚水潭店铺名称',
                         error or shown(name), '聚水潭店铺名称维护'))
            values = record.get('values') if isinstance(record, dict) else None
            unreadable = record is not None and not isinstance(values, dict)
            rows.extend((warehouse+' · '+title, '待核' if unreadable else shown((values or {}).get(key)), '分仓配送资料')
                        for key, (_, title) in CONTACT.items())
        return rows
