"""Store table and the effective settings for the focused store."""
from collections import Counter

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import QComboBox, QLabel, QListWidget, QWidget

from daily_desk import Brief, Indicators, Sections, menu_button, panel, row
from ui_controls import button, label


class StoresPage:
    GROUPS = ('全部门店', '已选门店', '未选门店', '需处理', '单仓供货', '双仓供货',
              '限额预算', '不限预算', '参数待核')

    def __init__(self, desk):
        self.desk, self.h = desk, desk.host
        h = self.h
        self.legacy, page = desk.page(h.store_page)
        self.kpis = Indicators(('本批门店', '已选计算', '单仓供货', '双仓供货', '限额预算', '不限预算', '需处理'))
        page.addWidget(self.kpis)
        left, groups = panel('门店分组')
        self.groups = QListWidget()
        self.groups.addItems(self.GROUPS)
        self.groups.setObjectName('dailyGroups')
        self.groups.setCurrentRow(0)
        self.groups.currentRowChanged.connect(h.filter_stores)
        groups.addWidget(self.groups)
        groups.addWidget(label('参数方案', 'consoleRowTitle'))
        self.presets = QComboBox()
        self.presets.addItem('全部参数方案', '')
        self.presets.currentIndexChanged.connect(h.filter_stores)
        groups.addWidget(self.presets)
        groups.addWidget(label('经营店型', 'consoleRowTitle'))
        self.types = QComboBox()
        self.types.addItem('全部店型','')
        self.types.currentIndexChanged.connect(h.filter_stores)
        groups.addWidget(self.types)
        groups.addStretch()
        middle, main = panel()
        tables = h.store_table
        h.store_search.setClearButtonEnabled(True)
        self.actions = QWidget()
        h.concurrency.setFixedWidth(53)
        h.automatic_lanes=__import__('prep_policy').auto_box(h.concurrency,auto=True)
        h.automatic_lanes.toggled.connect(h.touch)
        h.concurrency.valueChanged.connect(h.touch)
        self.actions.setLayout(row(button('上一步', lambda: h.navigate(0)), label('并发门店'), h.concurrency, h.automatic_lanes,
                                   h.calculate_btn))
        scope_bar = Brief()
        scope_bar.setToolTip('筛选只改变可见行。批量设置按已勾选门店，计算范围见底部。')
        self.scope = scope_bar
        self.quick = button('批量设置', lambda: __import__('parameter_quick_ui').open_quick(h,h,h.selected_codes(),'current'))
        self.preset = button('应用参数方案', lambda: __import__('parameter_preset_ui').choose_preset(h,h,h.selected_codes()))
        self.edit = button('编辑所选参数', lambda: h.edit_parameters(h.selected_codes()))
        self.select = button('全选筛选结果', lambda: h.select_all(True, True))
        self.operation = menu_button('更多维护', [
            ('全选本批可计算门店', lambda: h.select_all(True)),
            ('清空全部勾选', lambda: h.select_all(False)),
            ('查看已选门店', h.show_selected_stores),
            (None, None), ('默认配置、导入导出与其他维护', self.details),
        ])
        main.addLayout(row(label('门店配置', 'consoleHeading'), None, self.operation))
        main.addWidget(h.store_search)
        from joined_filter import Field
        from joined_fields import columns
        from joined_filter_ui import FilterBar
        from daily_tables import STORE_FIELDS
        fields=columns(STORE_FIELDS,mapping={2:Field('rows','商品行','number'),6:Field('budget','本次预算','money'),
                7:Field('template','方案','enum'),10:Field('local','地采行','number')})
        fields+= (Field('type','经营店型','enum'),Field('tags','门店标签','tags'),Field('region','区域','enum'))
        fields+=tuple(Field('flag'+str(i),name,'flag') for i,name in enumerate(self.GROUPS) if i)
        self.joined=FilterBar('daily.stores',fields,middle,table=tables,compact=True,
            scope_note='本批门店 · 计算仍按全部勾选',choices=self.options,pins=('type','template'))
        self.joined.changed.connect(h.filter_stores)
        main.addWidget(self.joined)
        main.addLayout(row(self.quick, self.preset, self.edit, self.select))
        main.addWidget(tables, 1)
        main.addWidget(scope_bar)

        right, info = panel('门店生效配置')
        self.name = label('', 'consoleRowTitle')
        info.addWidget(self.name)
        from product_holding_workbench import open_batch
        self.product_status = Brief()
        self.product_button = button('查看本店商品策略', lambda: open_batch(h, (tables.key(),)) if tables.key() else None)
        info.addWidget(self.product_status)
        info.addWidget(self.product_button)
        self.fields = {}
        for field in ('数据检查', '主仓 / 从仓', '本次预算', '参数方案与来源', '门店默认预算', '当前供货策略', '本店经营档案', '适用节日场景'):
            info.addWidget(label(field, 'consoleCardCaption'))
            value = QLabel('—')
            value.setWordWrap(True)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            info.addWidget(value)
            self.fields[field] = value
        self.view = button('查看完整生效参数', lambda: h.view_parameters(tables.key()))
        self.edit_one = button('编辑本店参数', lambda: h.edit_parameters([tables.key()]))
        info.addWidget(self.view)
        info.addWidget(self.edit_one)
        info.addWidget(h.scene_scope_btn)
        info.addStretch()
        from daily_desk import scroll_pane
        areas = Sections(desk, 'stores', middle, left=left, right=scroll_pane(right), sizes=[166, 686, 290])
        for control in areas.controls():
            main.itemAt(0).layout().addWidget(control)
        page.addWidget(areas, 1)
        column_menu = desk.column_menu(tables, 'stores', (0, 1, 3, 4, 5, 6, 7, 8), required=(0, 1))
        main.itemAt(0).layout().addWidget(column_menu)
        tables.selectionModel().currentChanged.connect(self.refresh_details)
        tables.model().modelReset.connect(self.refresh_details)

    def details(self):
        self.h.store_parameters_toggle.setChecked(True)
        self.desk.popup('门店配置维护', self.legacy, size=(1060, 620))

    def facets(self, code, entry):
        h = self.h
        selected = entry['check'].isChecked()
        mode = entry['mode'].currentIndex()
        primary, secondary = (entry[k].currentData() for k in ('primary', 'secondary'))
        return (True, selected, not selected, entry.get('invalid'), bool(primary and not secondary),
                bool(primary and secondary), mode == 2, mode == 1, h._mapping_error or entry.get('parameter_problem'))

    def source(self,code):
        from daily_tables import Cell
        from joined_fields import fact
        cells=self.h.store_table.source.values.get(code,())
        raw=tuple((v.text if v.sort is None or i!=6 else v.sort) if isinstance(v,Cell) else v for i,v in enumerate(cells))
        row=fact(self.joined.fields,raw)
        profile=self.desk.review.profiles.get(code,{})
        row.update(type=profile.get('store_type'),region=profile.get('region'),tags=profile.get('tags'))
        flags=self.facets(code,self.h.store_widgets[code])
        row.update(('flag'+str(i),bool(v)) for i,v in enumerate(flags) if i)
        return row

    def options(self,key):
        from joined_filter import standard
        f=self.joined.by_key[key]
        values=set()
        for code in self.h.store_widgets:
            value=self.source(code).get(key)
            if value is None: continue
            if f.kind=='tags': values.update(standard(f,value))
            else: values.add(value)
        return values

    def filter_keys(self):
        h = self.h
        search = h.store_search.text().strip().casefold()
        group = max(0, self.groups.currentRow())
        preset = self.presets.currentData()
        store_type = self.types.currentData()
        counts, matches = Counter(), set()
        for code, entry in h.store_widgets.items():
            if not all(token in (code+' '+entry['name']).casefold() for token in search.split()):
                continue
            if store_type and store_type != self.desk.review.profiles.get(code,{}).get('store_type'):
                continue
            current = h.store_presets.get(code) or {}
            if preset and preset != current.get('name','标准补货'):
                continue
            flags = self.facets(code, entry)
            for i, value in enumerate(flags):
                counts[i] += bool(value)
            if flags[group] and (not h.only_issues.isChecked() or entry.get('invalid')):
                matches.add(code)
        for i, name in enumerate(self.GROUPS):
            title = f'{name}  {counts[i]}'
            if self.groups.item(i).text() != title:
                self.groups.item(i).setText(title)
        matches=set(self.joined.match(sorted(matches),self.source,lambda k:k))
        before = h.store_table.key()
        h.store_table.proxy.filter_keys(matches)
        if h.store_table.key() is None:
            h.store_table.focus_key(before)
        outside = len(set(h.selected_codes()) - matches)
        self.scope.update_text(f'显示 {len(matches)} / {len(h.store_widgets)} 家 · 筛选外已选 {outside} 家')
        self.refresh_details()

    def refresh(self):
        h = self.h
        names = tuple(sorted({p['name'] for p in h.store_presets.values() if p.get('name')}))
        if names != tuple(self.presets.itemData(i) for i in range(1, self.presets.count())):
            prior = self.presets.currentData()
            with QSignalBlocker(self.presets):
                self.presets.clear()
                self.presets.addItem('全部参数方案', '')
                for text in names:
                    self.presets.addItem(text, text)
                self.presets.setCurrentIndex(max(0, self.presets.findData(prior)))
        types = tuple(sorted({p['store_type'] for c,p in self.desk.review.profiles.items()
                              if c in h.store_widgets and p.get('store_type')}))
        if types != tuple(self.types.itemData(i) for i in range(1,self.types.count())):
            last = self.types.currentData()
            with QSignalBlocker(self.types):
                self.types.clear()
                self.types.addItem('全部店型','')
                for store_type in types:
                    self.types.addItem(store_type,store_type)
                self.types.setCurrentIndex(max(0,self.types.findData(last)))
        self.types.setEnabled(bool(types))
        scope = getattr(h, 'store_scope', {})
        rows = h.store_widgets
        facets = [self.facets(s,v) for s,v in rows.items()]
        limited = sum(bool(f[6]) for f in facets)
        self.kpis.set({'本批门店': f'{len(rows)} 家', '已选计算': f"{scope.get('selected',0)} 家",
            '单仓供货': f'{sum(bool(f[4]) for f in facets)} 家', '双仓供货': f'{sum(bool(f[5]) for f in facets)} 家',
            '限额预算': f'{limited} 家', '不限预算': f'{sum(bool(f[7]) for f in facets)} 家',
            '需处理': f'{sum(bool(f[3]) for f in facets)} 家'})
        chosen = bool(h.selected_codes())
        for control in (self.quick, self.preset, self.edit):
            control.setEnabled(chosen and not h.readonly and not h.worker)
        self.select.setEnabled(bool(rows) and not h.readonly and not h.worker)
        h.refresh_store_scope(update_controls=False)

    def refresh_details(self, *_):
        h = self.h
        code = h.store_table.key()
        entry = h.store_widgets.get(code)
        self.view.setEnabled(bool(entry))
        self.product_button.setEnabled(bool(entry))
        from product_holding_workbench import store_text
        self.product_status.update_text(store_text(h, code) if entry else '待选择门店')
        self.edit_one.setEnabled(bool(entry) and not h.worker and not h.readonly)
        if not entry:
            self.name.setText('选择一行查看配置')
            for field in self.fields.values():
                field.setText('—')
            return
        self.name.setText(entry['name']+' · '+code)
        mode = entry['mode'].currentIndex()
        saved = h.saved_store_defaults.get(code, {}).get('ui', {}) if hasattr(h,'saved_store_defaults') else {}
        saved_mode = saved.get('mode', 0)
        display_budget = lambda m, amount: '不限预算' if m == 1 else (f'{amount} 元' if amount else '金额未设置') if m == 2 else '未设置'
        route = ' / '.join(entry[k].currentData() or '—' for k in ('primary','secondary'))
        status = entry['param_status'].toolTip().splitlines()
        profile = self.desk.review.profiles.get(code) or {}
        identity = ' · '.join(profile[k] for k in ('province','city','store_type','status') if profile.get(k))
        frozen = (h.loaded or {}).get('intake',{}).get('frozen')
        applicable = [s['title']+f" V{s['version']}" for s in self.desk.review.scenes
                      if not frozen and any(l['store']==code for l in s['lines'])]
        data = {'本店经营档案':identity or '待补录', '适用节日场景':'、'.join(applicable) or ('查看本轮场景核对' if frozen else '—'),
            '数据检查': f"商品 {entry['rows']:,} 行 · 地采 {entry['local']:,} 行\n{entry.get('message','待检查')}",
            '主仓 / 从仓': route, '本次预算': display_budget(mode, entry['amount'].text()),
            '参数方案与来源': '\n'.join(status[:1]+status[2:]) or '—',
            '门店默认预算': display_budget(saved_mode, str(saved.get('amount',''))),
            '当前供货策略': status[1] if len(status)>1 else '—'}
        for key, value in data.items():
            self.fields[key].setText(value)
