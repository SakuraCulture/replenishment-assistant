"""Data readiness view. Source identities come from the existing file check."""
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QAbstractItemView, QComboBox, QLineEdit, QWidget

from daily_desk import Brief, Indicators, Sections, menu_button, panel, row
from daily_tables import Cell, Grid, Rows
from ui_controls import button, label


class InputGrid(Grid):
    def __init__(self, host):
        super().__init__(Rows(('门店 / 文件', '数据来源', '资料日期', '商品行', '状态', '待处理原因', '操作')))
        self.host = host
        self.setAcceptDrops(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        for index, width in enumerate((172, 104, 105, 83, 92, 148, 101)):
            self.setColumnWidth(index, width)

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if urls and all(url.isLocalFile() and url.toLocalFile().lower().endswith('.xlsx') for url in urls):
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dropEvent(self, event):
        self.host.sales.add_paths([url.toLocalFile() for url in event.mimeData().urls()])
        event.acceptProposedAction()


class Preparation:
    def __init__(self, desk):
        self.desk, self.host = desk, desk.host
        h = self.host
        self.legacy, content = desk.page(h.import_page)
        self.counts, self.summary, self.records = {}, '', {}
        self.has_issues = False
        self.check_errors = {}
        self.kpis = Indicators(('本批门店', '已获取', '资料就绪', '待获取', '异常待核'))
        content.addWidget(self.kpis)
        middle, main = panel()
        self.grid = InputGrid(h)
        self.grid.setMinimumWidth(285)
        self.grid.doubleClicked.connect(self.activate)
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText('搜索门店名称或编码')
        self.search.textChanged.connect(self.filter)
        self.filters = QComboBox()
        for name in ('全部资料', '已就绪', '待获取', '待检查', '异常待核'):
            self.filters.addItem(name)
        self.filters.currentIndexChanged.connect(self.filter)
        self.range = Brief()
        self.grid.selectionModel().selectionChanged.connect(self.refresh_range)
        tools = menu_button('文件操作', [
            ('原文件与完整读取结果', self.details),
            ('下载补货模板', lambda: __import__('import_ui').download(h, 'sales')),
            ('移出本次文件列表', self.details),
            ('核对所选资料依据', self.selected_details),
            ('资料与连接维护', self.details),
        ])
        main.addLayout(row(label('门店补货资料', 'consoleHeading'), None, tools))
        self.add_button = button('添加补货文件', h.sales.choose)
        main.addLayout(row(h.aoxiang_fetch_btn, self.add_button, self.filters, None))
        main.addWidget(self.search)
        main.addWidget(self.grid, 1)
        main.addWidget(self.range)
        shared, side = panel('仓库与经营资料')
        self.catalogs = {}
        import warehouse_catalog
        for name in warehouse_catalog.WAREHOUSES:
            card, info = panel()
            info.addWidget(label(name, 'consoleRowTitle'))
            latest, pinned = label('', 'consoleNote'), label('', 'consoleNote')
            info.addWidget(latest)
            info.addWidget(pinned)
            options = [('更新资料', h.catalog_buttons[name]),
                       ('查看当前商品资料', lambda w=name: h.show_catalog(w)),
                       ('查看 45 天新品', lambda w=name: h.show_recent(w)),
                       ('查看本批采用信息', lambda w=name: self.catalog_detail(w))]
            info.addWidget(menu_button('仓资料操作', options))
            side.addWidget(card)
            self.catalogs[name] = latest, pinned
        side.addWidget(label('本次经营规则', 'consoleHeading'))
        self.plan = self.rule(side, '补货计划', h.plan_btn)
        self.scene = self.rule(side, '节假日与活动', h.scene_btn)
        self.product = self.rule(side, '新品来源', menu_button('新品操作', [
            ('查看作业所用清单', self.new_products), ('新品来源维护', self.details),
        ]))
        self.priority = self.rule(side, '必卖清单', menu_button('必卖操作', [
            ('查看各仓清单', h.show_priority), ('备份必卖清单', h.backup_priority),
        ]))
        side.addStretch()
        body = Sections(desk, 'prepare', middle, right=shared, sizes=[625, 330])
        main.itemAt(0).layout().addWidget(body.controls()[0])
        content.addWidget(body, 1)
        self.actions = QWidget()
        actions = row(h.conflict_btn, h.load_btn, h.next_btn)
        self.actions.setLayout(actions)
        h.next_btn.setText('下一步 · 门店配置')
        h.next_btn.setObjectName('primary')
        h.next_btn.setIcon(QIcon())
        main.itemAt(0).layout().addWidget(desk.column_menu(self.grid, 'prepare', range(7), required=(0,4)))

    def rule(self, layout, name, tool):
        value = label('', 'consoleNote')
        line = row(label(name, 'consoleRowTitle'), None, tool)
        layout.addLayout(line)
        layout.addWidget(value)
        return value

    def details(self):
        self.desk.popup('原文件、读取结果与共享资料维护', self.legacy, size=(1070, 805))

    def failed_checks(self, reports):
        self.check_errors = {report['path']:report['error'] for report in reports if report.get('error')}
        self.desk.schedule()

    def latest(self):
        h = self.host
        if not (h.loaded or {}).get('intake', {}).get('frozen'):
            return h.catalogs
        return self.desk.review.catalogs_current

    def product_context(self):
        h = self.host
        snapshot = getattr(h,'_calculation_settings',{})
        context = next((s.get('monthly_first_fill') for s in snapshot.values()
                        if s.get('monthly_first_fill')),None)
        if context is None:
            cached = getattr(h, '_source_context_cache', None)
            if cached and not h.readonly and not (h.loaded or {}).get('intake', {}).get('frozen'):
                context = cached[1]
        return context

    def new_products(self):
        h = self.host
        context = self.product_context()
        if context is None:
            if h.readonly:
                self.details()
            else:
                h.view_sources()
            return
        from interaction_ui import show_rows
        import new_product_sources as source
        show_rows(h, '作业所用新品清单', ['项目','模式 / 商品编码','日期 / 仓','版本 / 依据'], source.list_rows(context))

    def catalog_detail(self, warehouse):
        from interaction_ui import show_rows
        h = self.host
        current = (self.latest() or {}).get(warehouse) or {}
        adopted = (h.loaded or {}).get('catalogs', {}).get(warehouse) or {}
        rows = [[name, value.get('revision', '未留存'), value.get('imported_at', '未留存'),
                 value.get('source_path', '未留存'), value.get('source_sha256', '未留存')]
                for name, value in (('当前最新', current), ('本批采用', adopted))]
        show_rows(h, warehouse+'资料来源与版本', ['范围','版本','更新时间','原文件','SHA-256'], rows)

    def filter(self, *_):
        text, stage = self.search.text().strip().casefold(), self.filters.currentIndex()
        phases = (None, {'已就绪'}, {'待获取'}, {'待检查', '待识别'}, {'重复资料待核', '读取失败', '资料待核'})
        keys = {key for key, item in self.records.items()
                if text in (item['name']+' '+key).casefold() and (not stage or item['status'] in phases[stage])}
        self.grid.proxy.filter_keys(keys)
        self.refresh_range()

    def refresh_range(self, *_):
        selected = self.grid.selectionModel().selectedRows()
        self.range.update_text(f'显示 {self.grid.proxy.rowCount()} 项 · 已选 {len(selected)} 项')

    def selected_details(self):
        from interaction_ui import show_rows
        keys = [self.grid.key(i) for i in self.grid.selectionModel().selectedRows()]
        details = []
        for key in keys:
            info = self.records[key]
            for path in info['paths'] or ['—']:
                details.append([info['name'], info['status'], info['day'], info['note'] or '—', path])
        if details:
            show_rows(self.host, '所选资料依据', ['门店 / 文件','状态','资料日期','核对说明','文件'], details)
        else:
            self.details()

    def activate(self, index):
        key = self.grid.key(index)
        if not key or key not in self.records:
            return
        item = self.records[key]
        if index.column() == 6 and item['status'] == '重复资料待核':
            self.host.conflict_btn.click()
        elif index.column() == 6 and item['status'] == '待获取':
            self.host.aoxiang_fetch_btn.click()
        elif item['paths']:
            from interaction_ui import show_rows
            show_rows(self.host, item['name']+' · 资料明细', ['项目','值'],
                      [['检查状态', item['status']], ['实际资料日期', item['day']],
                       ['诊断', item['note'] or '—'], *[['原文件', path] for path in item['paths']]])
        else:
            self.details()

    def refresh(self):
        h = self.host
        loaded = h.loaded or {}
        plan = h.active_plan or {}
        input_facts = {}
        checked_filepaths = set()
        sources = set(h.sales.paths)
        if not sources:
            sources = set(loaded.get('sales',[]))
        errors = {p:message for p,message in self.check_errors.items() if h.input_dirty and p in sources}
        for report in loaded.get('intake', {}).get('files', []):
            path = report['path']
            if h.input_dirty and path not in sources:
                continue
            checked_filepaths.add(path)
            if report.get('error'):
                errors[path] = report['error']
            for code, fields in report.get('verified_stores', {}).items():
                facts = input_facts.setdefault(code, {'paths': [], 'rows': 0, 'days': set(), 'sources': set()})
                facts['paths'].append(path)
                facts['rows'] += fields.get('rows', 0)
                facts['days'].update(fields.get('days', ()))
                facts['sources'].add(report.get('source') or ('人工导入' if 'verified_stores' in report else '已检查文件'))
        if not h.input_dirty:
            checked_filepaths.update(loaded.get('sales', ()))
        planned = {entry['code']: entry['name'] for entry in plan.get('stores', ())}
        names = {**planned, **loaded.get('stores', {})}
        records = {}
        ready = waiting = exceptions = acquired = 0
        for code, name in names.items():
            facts = input_facts.get(code) or {}
            w = h.store_widgets.get(code, {})
            confirmed = code in loaded.get('stores', {})
            present = bool(facts) or confirmed
            acquired += present
            blocked = loaded.get('blocked', {}).get(code, 0)
            if not present:
                status, note = '待获取', '计划范围内尚无已识别资料'
                waiting += 1
            elif blocked:
                status, note = '重复资料待核', f'{blocked} 组冲突待选择原件'
                exceptions += 1
            elif h.input_dirty:
                status, note = '待检查', '当前文件或共享资料已变化'
            else:
                status, note = '已就绪', ''
                ready += 1
            days = sorted(facts.get('days', ()))
            records[code] = {'name': name, 'rows': facts.get('rows', w.get('rows')),
                             'day': '—' if not days else days[0] if len(days) == 1 else days[0]+' 至 '+days[-1],
                             'status': status, 'note': note, 'paths': facts.get('paths', []),
                             'source': '／'.join(sorted(facts.get('sources', ()))) or ('原作业快照' if present else '—')}
        for path, error in errors.items():
            checked_filepaths.add(path)
            records['file:'+path] = {'name': Path(path).name, 'rows': None, 'day': '—', 'status': '读取失败',
                                     'note': error, 'paths': [path], 'source': '补货文件'}
        for path in h.sales.paths:
            if path not in checked_filepaths:
                records['file:'+path] = {'name': Path(path).name, 'rows': None, 'day': '—', 'status': '待识别',
                                         'note': '检查后确定门店归属', 'paths': [path], 'source': '补货文件'}
        if records != self.records:
            self.records = records
            grid_rows = {}
            for key, value in records.items():
                qty, status = value['rows'], value['status']
                operation = {'待获取': '重新获取', '重复资料待核': '处理冲突'}.get(status, '查看详情')
                tone = 'ready' if status == '已就绪' else 'blocked' if status == '读取失败' else 'review'
                grid_rows[key] = (Cell(value['name'], tip=(key if not key.startswith('file:') else key[5:])),
                    value['source'], value['day'], Cell(f'{qty:,}' if qty is not None else '—', qty),
                    Cell(status, tone=tone), Cell(value['note'] or '—'), operation)
            selected = self.grid.key()
            self.grid.source.replace(grid_rows)
            self.filter()
            self.grid.focus_key(selected)
        self.counts = {'本批门店': len(names), '已获取': acquired, '资料就绪': ready,
                       '待获取': waiting, '异常待核': exceptions}
        self.kpis.set({key: f'{count} 家' for key, count in self.counts.items()})
        unknown = sum(key.startswith('file:') and doc['status'] == '待识别' for key, doc in records.items())
        self.has_issues = bool(exceptions or errors)
        duplicates = loaded.get('intake',{}).get('duplicates',0)
        unresolved = sum(entry.get('choice') is None for entry in loaded.get('intake',{}).get('conflicts', ()))
        self.summary = (f'{ready} 家就绪 · {waiting} 家待获取 · {exceptions} 家门店待核 · '
                        f'{len(errors)} 份失败 · {unknown} 份待识别 · 冲突 {unresolved} 组 · 去重 {duplicates} 行')
        latest_catalogs = self.latest()
        for wh, (latest, pinned) in self.catalogs.items():
            current = (latest_catalogs or {}).get(wh)
            source = loaded.get('catalogs', {}).get(wh)
            latest.setText('当前 · 正在读取本机版本' if latest_catalogs is None else self.catalog_text('当前', current))
            pinned.setText(self.catalog_text('本批', source))
            latest.setToolTip(str(current.get('source_path', '')) if current else '')
            pinned.setToolTip(str(source.get('source_path', '')) if source else '')
        self.plan.setText(f"{plan['name']} · {len(planned)} 家 · {plan.get('version', plan.get('revision', '版本见详情'))}"
                          if plan else '未采用补货计划')
        self.plan.setToolTip(h.plan_note.toolTip())
        chosen = set(h.selected_codes()) or set(planned)
        applied = []
        for scene in self.desk.review.scenes:
            affected = {item['store'] for item in scene['lines']} & chosen
            if affected:
                applied.append(f"{scene['title']} V{scene['version']} · {len(affected)} 家 · {scene['start']} 至 {scene['end']}")
        self.scene.setText(applied[0] if len(applied)==1 else f'{len(applied)} 个适用场景' if applied else '查看本批业务日及适用范围')
        self.scene.setToolTip('\n'.join(applied))
        import new_product_sources as sources
        context = self.product_context() or {}
        profile = context.get('focus') if context else (h.new_focus if h.readonly else h.offered_focus)
        selected_sources = context.get('warehouses',{})
        options = []
        for wh in self.catalogs:
            source = selected_sources.get(wh) or {}
            mode = source.get('mode') or (None if h.readonly else h.source_selectors[wh].currentData())
            description = sources.LABELS.get(mode, '原作业未留存')
            revision = source.get('revision')
            if mode == sources.STATIC and profile:
                import new_product_focus as focus
                description += f" · {len(focus.members(profile)):,} 款"
                revision = profile['revision']
            elif mode == sources.DYNAMIC and 'members' in source:
                description += f" · {len(source['members']):,} 款"
            if revision:
                description += f' · {revision[:12]}'
            options.append(f'{wh} {description}')
        self.product.setText('\n'.join(options))
        self.product.setToolTip(h.focus_label.text())
        must = (h.profile or {}).get('warehouses',{})
        self.priority.setText('\n'.join(f"{wh} {must[wh]['count']:,} 款 · {must[wh]['catalog_revision'][:12]}"
                                        for wh in self.catalogs if wh in must)
                              or ('旧版清单 · 详情见来源' if h.profile else '必卖资料待检查'))
        self.priority.setToolTip(h.profile_label.text())

    @staticmethod
    def catalog_text(label, catalog):
        if not catalog:
            return label+' · 未留存'
        count = catalog.get('count')
        if count is None and 'items' in catalog:
            count = len(catalog['items'])
        number = f'{count:,} 款' if count is not None else '款数未留存'
        pending = catalog.get('quarantine_count')
        stamp = str(catalog.get('imported_at') or '时间未留存')[:16].replace('T', ' ')
        return f"{label} · {number}" + (f' · 待核 {pending} 行' if pending else '') + (
            f"\n{stamp} · {str(catalog.get('revision', '未留存'))[:14]}")