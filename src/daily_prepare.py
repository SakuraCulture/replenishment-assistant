"""Data readiness view. Source identities come from the existing file check."""
from pathlib import Path
from store_actions import StoreActions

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
        for index, width in enumerate((172, 104, 105, 83, 92, 148, 166)):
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


class Preparation(StoreActions):
    def __init__(self, desk):
        self.desk, self.host = desk, desk.host
        h = self.host
        self.legacy, content = desk.page(h.import_page)
        self.counts, self.summary, self.records = {}, '', {}
        self.has_issues = False
        self.check_errors = {}
        self.originals = {}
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
            ('恢复中断计算', lambda:__import__('manual_checkpoint').open_pending(h)),
            ('多店准备方式', lambda:__import__('prep_policy').controls(h,h.work_repository)),
            ('履约处理方式', lambda:__import__('fulfillment_io_policy').controls(h,h.work_repository)),
            ('资料与连接维护', self.details),
        ])
        from operating_data.picker import open_picker
        self.version_button=button('选择经营版本',lambda:open_picker(h))
        self.version_button.setToolTip('按本日原采集号和门店使用已核验的建议，不重新下载')
        main.addLayout(row(label('门店补货资料', 'consoleHeading'), None, self.version_button,tools))
        self.add_button = button('添加补货文件', lambda:h.sales.choose(host=h))
        self.replace_button = button('替换所选资料', self.replace_selected)
        self.replace_button.setEnabled(False)
        self.reuse_button=button('经营资料复用',self.open_sources)
        self.reuse_button.setObjectName('reusableInputs')
        self.reuse_button.setToolTip('查看本机版本和冻结依据、使用可用资料、仅补取缺失或更新勾选门店')
        main.addLayout(row(h.aoxiang_fetch_btn, self.add_button, self.filters, None,self.reuse_button))
        search = row(self.search, self.replace_button)
        search.setStretch(0, 1)
        main.addLayout(search)
        from joined_filter_ui import FilterBar, Field
        self.joined=FilterBar('daily.sources',(
            Field('name','门店或文件',column=0), Field('code','门店编码','code'),
            Field('source','数据来源','enum',column=1), Field('day','资料日期','date',column=2),
            Field('rows','商品行','number',column=3), Field('status','状态','enum',column=4),
            Field('note','待处理原因',column=5)),middle,table=self.grid,compact=True,
            scope_note='仅定位资料 · 顶部指标及计算按本批',choices=lambda k:{r[k] for r in self.records.values() if r.get(k)})
        self.joined.changed.connect(self.filter)
        main.addWidget(self.joined)
        main.addWidget(self.grid, 1)
        main.addWidget(self.range)
        main.addLayout(self.action_buttons())
        self.guidance = Brief()
        main.addWidget(self.guidance)
        from daily_prepare_controls import DataControls
        self.controls = DataControls(desk, self.details)
        body = Sections(desk, 'prepare', middle, right=self.controls, sizes=[625, 368],
                        right_show_width=625)
        self.controls_scroll = body.panes['right']
        self.controls_scroll.setMinimumWidth(316)
        main.itemAt(0).layout().addWidget(body.controls()[0])
        content.addWidget(body, 1)
        self.actions = QWidget()
        self.calculate = button('获取资料并计算', lambda: h.production.begin(), True)
        self.calculate.setObjectName('primary')
        self.calculate.setAccessibleName('获取资料并计算')
        self.calculate.setProperty('productionAction', 'prepareCalculate')
        self.ready_only = button('只计算已就绪门店', lambda: h.production.calculate())
        self.ready_only.setVisible(False)
        actions = row(h.conflict_btn, h.load_btn, h.next_btn, self.ready_only, self.calculate)
        self.actions.setLayout(actions)
        h.next_btn.setText('门店与参数')
        h.next_btn.setObjectName('')
        h.next_btn.setIcon(QIcon())
        h.aoxiang_fetch_btn.setObjectName('')
        h.aoxiang_fetch_btn.setText('翱象取数 / 恢复')
        main.itemAt(0).layout().addWidget(desk.column_menu(self.grid, 'prepare', range(7), required=(0,4)))

    def open_sources(self):
        from operating_data.dashboard import open_sources
        open_sources(self)

    def details(self):
        self.desk.popup('原文件、读取结果与共享资料维护', self.legacy, size=(1070, 805))

    def failed_checks(self, reports):
        self.check_errors = {report['path']:report['error'] for report in reports if report.get('error')}
        self.desk.schedule()

    def filter(self, *_):
        text, stage = self.search.text().strip().casefold(), self.filters.currentIndex()
        phases = (None, {'已就绪'}, {'待获取'}, {'待检查', '待识别'}, {'重复资料待核', '读取失败', '资料待核', '配置待核'})
        keys = {key for key, item in self.records.items()
                if text in (item['name']+' '+key).casefold() and (not stage or item['status'] in phases[stage])}
        if hasattr(self,'joined'):
            from joined_fields import cell_value
            def project(key):
                item=self.records[key]
                return {f.key:cell_value(f,item.get(f.key)) for f in self.joined.fields} | {
                       'code':None if key.startswith('file:') else key}
            keys=set(self.joined.match(list(keys),project,lambda k:k))
        self.grid.proxy.filter_keys(keys)
        self.refresh_range()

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
        if index.column() == 6:
            self.act(key)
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
        self.originals = self.updates.sources() if plan and not h.readonly else {}
        input_facts = {}
        checked_filepaths = set()
        sources = set(h.sales.paths)
        if not sources:
            sources = set(loaded.get('sales',[]))
        errors = {p:message for p,message in self.check_errors.items() if h.input_dirty and p in sources}
        for path in self.updates.pending:
            if path in self.updates.errors:
                errors[path] = self.updates.errors[path]
        for report in loaded.get('intake', {}).get('files', []):
            path = report['path']
            if h.input_dirty and path not in sources:
                continue
            checked_filepaths.add(path)
            if report.get('error'):
                errors[path] = report['error']
            for code, fields in report.get('verified_stores', {}).items():
                if code not in loaded.get('stores', {}):
                    continue
                facts = input_facts.setdefault(code, {'paths': [], 'rows': 0, 'days': set(), 'sources': set()})
                facts['paths'].append(path)
                facts['rows'] += fields.get('rows', 0)
                facts['days'].update(fields.get('days', ()))
                ref=(report.get('operating') or {}).get('ref',{})
                source=report.get('source') or ('人工导入' if 'verified_stores' in report else '已检查文件')
                facts['sources'].add('经营版本 '+ref['dataset'][:10] if ref.get('dataset') else source)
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
            present = confirmed
            acquired += present
            blocked = loaded.get('blocked', {}).get(code, 0)
            if not present:
                status, note = '待获取', h.production.acquisition_issues.get(code, '计划范围内尚无已识别资料')
                if code in self.originals:
                    info = self.originals[code]
                    note = ('原件已验收，可直接采用' if info['accepted'] else '沿原任务接续，不新建导出') + ' · '+info['command_id']
                waiting += 1
            elif blocked:
                status, note = '重复资料待核', f'{blocked} 组冲突待选择原件'
                exceptions += 1
            elif h.input_dirty:
                status, note = '待检查', '当前文件或共享资料已变化'
            elif w.get('invalid'):
                status, note = '配置待核', w['message']
                exceptions += 1
            else:
                status, note = '已就绪', ''
                ready += 1
            if code in self.updates.revisions:
                note = (note+' · ' if note else '')+f"已签发 V{self.updates.revisions[code]:03}，原单保留"
            if code in self.updates.changed:
                note = '已更新，等待本店计算' + (' · '+note if note else '')
            days = sorted(facts.get('days', ()))
            records[code] = {'name': name, 'rows': facts.get('rows', w.get('rows')),
                             'day': '—' if not days else days[0] if len(days) == 1 else days[0]+' 至 '+days[-1],
                             'status': status, 'note': note, 'paths': facts.get('paths', []),
                             'source': '／'.join(sorted(facts.get('sources', ()))) or ('原作业快照' if present else '—')}
        for path, error in errors.items():
            checked_filepaths.add(path)
            records['file:'+path] = {'name': Path(path).name, 'rows': None, 'day': '—', 'status': '读取失败',
                                     'note': error, 'paths': [path], 'source': '补货文件'}
        for path in dict.fromkeys([*h.sales.paths, *self.updates.pending]):
            if path not in checked_filepaths or (path in self.updates.pending and path not in errors):
                records['file:'+path] = {'name': Path(path).name, 'rows': None, 'day': '—', 'status': '待识别',
                                         'note': '检查后确定门店归属', 'paths': [path], 'source': '补货文件'}
        for key, value in records.items():
            value['action'] = self.operation(key, value)
        if records != self.records:
            from PySide6.QtCore import QItemSelectionModel
            prior = self.selection()
            self.records = records
            grid_rows = {}
            for key, value in records.items():
                qty, status = value['rows'], value['status']
                operation = value['action']
                tone = 'ready' if status == '已就绪' else 'blocked' if status == '读取失败' else 'review'
                grid_rows[key] = (Cell(value['name'], tip=(key if not key.startswith('file:') else key[5:])),
                    value['source'], value['day'], Cell(f'{qty:,}' if qty is not None else '—', qty),
                    Cell(status, tone=tone), Cell(value['note'] or '—'), operation)
            selected = self.grid.key()
            self.grid.source.replace(grid_rows)
            self.filter()
            self.grid.focus_key(selected)
            if len(prior) > 1:
                flags = QItemSelectionModel.SelectionFlag
                for code in prior:
                    if code in self.grid.source.indices:
                        idx = self.grid.proxy.mapFromSource(self.grid.source.index(self.grid.source.indices[code], 0))
                        if idx.isValid():
                            self.grid.selectionModel().select(idx, flags.Select | flags.Rows)
        self.counts = {'本批门店': len(names), '已获取': acquired, '资料就绪': ready,
                       '待获取': waiting, '异常待核': exceptions}
        self.kpis.set({key: f'{count} 家' for key, count in self.counts.items()})
        unknown = sum(key.startswith('file:') and doc['status'] == '待识别' for key, doc in records.items())
        self.has_issues = bool(exceptions or errors)
        duplicates = loaded.get('intake',{}).get('duplicates',0)
        unresolved = sum(entry.get('choice') is None for entry in loaded.get('intake',{}).get('conflicts', ()))
        self.summary = (f'{ready} 家就绪 · {waiting} 家待获取 · {exceptions} 家门店待核 · '
                        f'{len(errors)} 份失败 · {unknown} 份待识别 · 冲突 {unresolved} 组 · 去重 {duplicates} 行')
        root=h.work_repository.path.parent
        exists=(root/'operating_data').exists() or (root/'.operating-data.json').exists()
        self.reuse_button.setText('经营资料复用' if exists else '核对本地索引')
        self.reuse_button.setToolTip('已许可资料按同日、同店及原任务自动匹配。可查看本批依据、未命中原因或调整范围。'
                                    if exists else '本地索引尚未就绪，请核对资料位置。原件保留。')
        self.reuse_button.setEnabled(not (h.worker or h.closing or h.readonly or self.updates.busy))
        self.controls.refresh(loaded, plan, planned)
        h.production.refresh(self.calculate, self.ready_only, self.guidance)
        self.refresh_range()
