"""Catalog navigation and shareable product search in the native workbench."""
from contextlib import closing
from pathlib import Path
import re

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QMessageBox, QPlainTextEdit, QVBoxLayout, QWidget,
)

from app_defaults import WAREHOUSES
from business_ui import run
from configuration_ui import Board, fit_dialog, heading
from console_layout import ResponsiveGrid
from daily_desk import Brief, menu_button, row
from product_catalog import CONFIG_FIELDS, has_price_filter, parse_codes, price_sites, price_summary, sort_prices, text
import product_catalog_price as pricing
from product_catalog_filters import Filters
from product_catalog_tasks import LatestRead, manager
from product_strategy_identity import SKU_UNIT
from runtime_support import Cancelled, checkpoint
from ui_controls import button, label

GROUPS = (('', '全部商品'), ('必卖', '必卖商品'), ('动态新品', '动态新品'), ('静态新品', '运营静态新品'),
          ('双仓', '双仓商品'), ('仅河北仓','仅河北仓'), ('仅山东仓','仅山东仓'), ('待核','资料待核'))
COLUMNS = (('name', '商品名称', 270), ('sku','商品编码',119), ('coverage','目录来源',90),
           ('unit','库存单位',82), ('category','原始类目',102), ('tags','各仓标签',138),
           ('barcode','商品条码',140), ('model','模型分类',90), ('issue','资料检查',105),
           ('hb_price','河北基本售价',123), ('sd_price','山东基本售价',123), ('price_hits','售价命中',150))
PRICE_FIELDS = ('name','sku','unit','hb_price','sd_price','price_hits','category')
PICK_PRICE_FIELDS = ('name','sku','hb_price','sd_price')
CHECK = ('check','选',33)
PAGE_SIZE = 100


def value(raw):
    return '未知' if raw is None or raw == '' else raw


def joined(values, unknown='未知'):
    return ' / '.join(dict.fromkeys(str(v) for v in values if v not in (None, ''))) or unknown


def labels(site):
    return '未留存标签列' if site.tags is None else text(site.raw.get('商品标签')) or '无标签'


def short_date(date):
    return date.replace('T',' ')[5:16] if date else '未留存时间'


def warehouse_prices(product, *, purchase=False):
    return tuple((product.sites[w].purchase if purchase else product.sites[w].sale_price).caption
                 if product and w in product.sites else '无仓资料'
                 for w in WAREHOUSES)


def display(product, spec=None):
    sites = product.sites
    states = ('身份待核' if product.identity_issue else '资料待核' if product.issues else '已核对')
    name = '身份待核 · '+product.sku if '同一商品编码' in product.identity_issue else product.name
    return (name, product.sku, '双仓' if len(sites)==2 else next(iter(sites)),
            product.unit or ('待核' if product.identity_issue else SKU_UNIT),
            joined((' › '.join(filter(None, site.category)) for site in sites.values())),
            joined((f'{wh[:2]} · {labels(site)}' for wh, site in sites.items())),
            joined(product.barcodes), joined(site.model for site in sites.values()), states,
            *warehouse_prices(product, purchase=spec is not None and spec.price_basis == 'purchase'),
            price_summary(price_sites(product,spec),lack='—') if spec and has_price_filter(spec) else '—')


def summary_row(summary, *controls):
    layout = row(*controls)
    layout.insertWidget(0, summary, 1)
    return layout


def detail(product, catalog):
    output = [
        ('商品编码', product.sku), ('已核条码', joined(product.barcodes)),
        ('策略库存单位', product.unit or ('待核' if product.identity_issue else SKU_UNIT)),
    ]
    if product.observation:
        proof = product.observation['evidence']
        dates = joined(proof['dates'], '原表未留存日期')
        output.append(('翱象核对依据', f"{proof['file']} · {dates}"))
    if product.identity_issue or product.issues:
        output.append(('待核原因', '；'.join(filter(None, (product.identity_issue, *product.issues)))))
    for warehouse in WAREHOUSES:
        if not (site := product.sites.get(warehouse)):
            output.append((warehouse, '无该仓记录'))
            continue
        original = site.raw
        revision = catalog.meta[warehouse]['revision']
        output.extend([
            (warehouse, f"{value(original.get('商品状态'))} · {revision[:8]}"),
            ('原始类目 / 模型分类', joined(site.category) + ' / ' + str(value(site.model))),
            ('仓条码 / 仓单位', joined(site.barcodes) + ' / ' + str(value(site.unit))),
            ('基本售价', site.sale_price.caption), ('基本售价依据', site.sale_price.source),
            ('基本售价版本', revision or '未留存版本'),
            ('最小出库量 / 装箱', f"{value(site.outbound)} / {value(site.box)}"),
            ('商品规格', value(original.get('颜色及规格') or original.get('商品规格'))),
            ('整箱／拆零属性', value(site.packing)), ('原始标签', labels(site)),
            ('必卖 / 动态新品 / 静态新品', ' / '.join(flag(v) for v in (site.must_sell, site.dynamic, site.static))),
        ])
        if site.dynamic_note and site.dynamic is None:
            output.append(('动态识别依据', site.dynamic_note))
    return output


def flag(answer):
    return '未知' if answer is None else '是' if answer else '否'


class Pager(QWidget):
    moved = Signal()

    def __init__(self):
        super().__init__()
        self.index, self.count = 0, 0
        self.previous = button('上一页', lambda: self.move(-1))
        self.next = button('下一页', lambda: self.move(1))
        self.caption = label('')
        layout = row(self.previous, self.caption, self.next)
        layout.setContentsMargins(0, 0, 0, 0)
        self.setLayout(layout)
        self.total(0)

    def total(self, n):
        self.count = (n + PAGE_SIZE-1) // PAGE_SIZE
        self.index = min(self.index, max(0, self.count-1))
        self.previous.setEnabled(self.index > 0)
        self.next.setEnabled(self.index+1 < self.count)
        self.caption.setText(f'{self.index+1} / {self.count}' if self.count else '0 / 0')

    def move(self, amount):
        self.index += amount
        self.moved.emit()

    def subset(self, keys):
        start = self.index * PAGE_SIZE
        return keys[start:start+PAGE_SIZE]


class Publications(QWidget):
    def __init__(self, owner, parent):
        super().__init__(parent)
        self.manager = owner
        self.warehouses = {wh: Brief() for wh in WAREHOUSES}
        self.stats = Brief()
        self.note = Brief()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addLayout(summary_row(self.stats, *owner.actions()))
        layout.addWidget(ResponsiveGrid(list(self.warehouses.values()), 2, 260, spacing=6))
        layout.addWidget(self.note)
        self.render()
        owner.loaded.connect(self.render)
        owner.load_error.connect(self.note.update_text)
        owner.progress.connect(self.note.update_text)
        owner.refresh_progress.connect(self.render)

    def render(self, *_):
        catalog = self.manager.data
        self.stats.update_text(f'统一目录 {len(catalog.products):,} 款 · 资料待核 {catalog.waiting:,} 款'
                               if catalog else '本地资料待读取')
        for warehouse, field in self.warehouses.items():
            meta = catalog.meta.get(warehouse, {}) if catalog else {}
            status, failure = self.manager.refresh_status.get(warehouse, ('', ''))
            cache_error = catalog.errors.get(warehouse, '') if catalog else ''
            state = status or ('读取待核' if cache_error else '本地缓存' if meta else '没有已发布资料')
            if meta:
                displayed = (f"{warehouse} {meta['count']:,} 款 · {short_date(meta['imported_at'])}"
                             f" · {meta['revision'][:8]} · {state}")
                proof = ('最近成功发布 '+str(meta.get('imported_at'))+'\n完整版本 '+meta['revision']
                         +'\n来源 '+Path(meta.get('source_path','')).name)
            else:
                displayed, proof = f'{warehouse} · {state}', '未读取到本地有效版本'
            field.update_text(displayed)
            field.setToolTip('\n'.join(filter(None, (displayed, failure, cache_error, proof))))
        warnings = []
        if catalog:
            warnings.extend(w+' '+reason for w,reason in catalog.errors.items())
            warnings.extend(w+' '+reason for w,reason in catalog.source_errors.items())
        warnings.extend(f'{wh} {reason}' for wh, (status, reason) in self.manager.refresh_status.items()
                        if reason and status in ('连接待核','刷新待核'))
        basis = f'当前公共资料 · 动态新品按 {catalog.day} 判定' if catalog else '正在读取最新本地资料'
        if catalog and catalog.enrichment_pending:
            basis += ' · 正在补读原表价格及规格'
        if catalog and catalog.static_profile:
            profile = catalog.static_profile
            basis += f" · 运营静态清单 {profile['name']} · {profile['revision'][:8]}"
        if catalog and catalog.focus_error:
            warnings.append('静态清单读取待核 '+catalog.focus_error)
        if catalog and catalog.mapping_error:
            warnings.append('模型分类读取待核 '+catalog.mapping_error)
        self.note.update_text(' · '.join(warnings) or basis)
        self.note.setToolTip('\n'.join(warnings) or basis)


def catalog_search(catalog, spec, group, path, store, sort_column, descending, cancel, excluded_skus=()):
    from dataclasses import replace
    from product_strategies import Repository
    configured = (Repository(path).configured(catalog.day, store, field=CONFIG_FIELDS[spec.attribute])
                  if spec.attribute in CONFIG_FIELDS else ())
    keys = catalog.query(spec, configured=configured, cancel=cancel)
    if excluded_skus:
        keys = [sku for sku in keys if sku not in excluded_skus]
    if group:
        if group in ('双仓', '仅河北仓', '仅山东仓'):
            subquery = replace(spec, coverage=group)
        else:
            subquery = replace(spec, attribute=group)
        group_configured = () if group not in ('已配置','未配置') else configured
        keys = catalog.query(subquery, scope=keys, configured=group_configured, cancel=cancel)
    if spec.price_order:
        return keys
    if COLUMNS[sort_column][0] in ('hb_price','sd_price','price_hits'):
        warehouse = dict(zip(('hb_price','sd_price'),WAREHOUSES)).get(COLUMNS[sort_column][0])
        return sort_prices(catalog,keys,spec,cancel,warehouse=warehouse,descending=descending)
    if sort_column == 0:
        keys.sort(key=lambda sku: (catalog.products[sku].name.casefold(), sku), reverse=descending)
    elif sort_column == 1:
        keys.sort(reverse=descending)
    else:
        keys.sort(key=lambda sku: (str(display(catalog.products[sku])[sort_column]).casefold(), sku),
                  reverse=descending)
    checkpoint(cancel)
    return keys


class Browser(QWidget):
    results_changed = Signal()
    added = Signal(object)
    focused = Signal(str)

    def __init__(self, host, parent=None, *, picker=False, single=False, store=None, actual_prices=False,
                 price_basis='sale', excluded_skus=()):
        super().__init__(parent)
        self.host, self.manager = host, manager(host)
        self.picker, self.single, self.store = picker, single, store
        self.excluded_skus = frozenset(excluded_skus)
        self.data = self.display_data = None
        self.keys = []
        self.in_scope = set()
        self.known = {}
        self.last_checked = set()
        self.query_pending = True
        self.query_error = ''
        self.spec = None
        self.choice_specs = {}
        self.actual_scope = actual_prices
        self.loader = LatestRead(self)
        self.loader.ready.connect(self.load_results)
        self.trigger = QTimer(self)
        self.trigger.setSingleShot(True)
        self.trigger.setInterval(125)
        self.trigger.timeout.connect(self.search)
        main = QVBoxLayout(self)
        main.setSpacing(5)
        main.setContentsMargins(0, 0, 0, 0)
        self.publications = Publications(self.manager, self)
        main.addWidget(self.publications)
        self.filters = Filters(self, actual_prices=actual_prices, price_basis=price_basis)
        if store:
            self.filters.attribute.setToolTip('策略状态按当前门店、当前业务日期的有效策略判断')
        else:
            self.filters.attribute.setToolTip('策略状态按当前业务日期任一门店有有效策略判断')
        main.addWidget(self.filters)
        self.filters.changed.connect(self.queue)
        primary_fields = PICK_PRICE_FIELDS if picker else PRICE_FIELDS
        price_title = self.filters.price_title
        columns = COLUMNS
        if price_basis == 'purchase':
            columns = tuple((key, title.replace('基本售价', '采购价').replace('售价命中', '采购价命中'), width)
                            for key, title, width in COLUMNS)
            primary_fields = (*primary_fields, 'price_hits')
        self.board = Board(self, 'productSelector' if picker else 'productCatalog', '商品清单',
                           (CHECK, *columns) if picker and not single else columns, GROUPS,
                           selectable=picker and not single, details=not picker or single,
                           panel_thresholds=(1220,1070) if picker else (1030,1260),
                           selection_actions=[('勾选本页', self.check_page), ('勾选筛选结果', self.check_all),
                                              ('清空选择', self.clear_checked)],
                           field_views={'常用':primary_fields,price_title+'与匹配仓':('name','sku','hb_price','sd_price','price_hits'),
                                        '原始类目与标签': ('name','sku','coverage','unit','category','tags'),
                                        '资料核对':tuple(col[0] for col in COLUMNS)})
        if 'fields' not in self.board.pref:
            self.board.set_fields(primary_fields,save=False)
        elif not {'hb_price','sd_price'}.intersection(self.board.visible_fields):
            self.board.toolbar.insertWidget(1,button('查看'+price_title+'列',lambda:self.board.set_fields(primary_fields)))
        self.board.grouped.connect(self.queue)
        self.board.focused.connect(self.focus)
        self.board.table.doubleClicked.connect(self.activate)
        self.board.model.changed.connect(self.selection_caption)
        self.board.table.horizontalHeader().sortIndicatorChanged.connect(self.queue)
        if picker and not single:
            self.board.toolbar.insertWidget(1, button('勾选本页', self.check_page))
            self.board.toolbar.insertWidget(2, button('勾选筛选', self.check_all))
        self.board.toolbar.addWidget(menu_button('批量编码', [('粘贴编码', self.paste), ('读取 Excel', self.choose_book)]))
        from joined_filter_ui import FilterBar
        from joined_fields import warehouse_fields, WAREHOUSE_SCOPES
        self.joined = FilterBar(('picker.' if picker else 'catalog.')+price_basis,
            warehouse_fields(purchase=price_basis=='purchase',offset=self.board.first_data_column),
            self, table=self.board.table, pins=('tags','warehouse','price'),
            scope_note='在上方范围内筛选 · 同一仓档满足整组，按商品编码去重',
            scopes=WAREHOUSE_SCOPES, deferred=True, cancellable=True, compact=picker, detail=self.board.summary,
            as_of=lambda: self.data.day if self.data else None, choices=self.filter_choices)
        self.joined.changed.connect(self.queue)
        self.filters.reset_button.clicked.connect(self.joined.clear)
        main.addWidget(self.joined)
        main.addWidget(self.board, 1)
        self.pager = Pager()
        self.pager.moved.connect(self.render)
        self.result_note = Brief()
        main.addLayout(summary_row(self.result_note, self.pager))
        self.manager.loaded.connect(self.adopt)
        self.manager.load_error.connect(self.selection_caption)
        if self.manager.data is not None:
            self.adopt(self.manager.data)

    @property
    def checked(self):
        return self.board.model.checked

    def start(self):
        self.manager.schedule()

    def adopt(self, data):
        if self.isVisible() and self.data is data and self.keys:
            return
        self.data = data
        self.filters.adopt(data)
        self.queue()

    def queue(self, *_):
        self.query_pending = True
        self.query_error = ''
        self.loader.stop()
        self.trigger.start()
        self.selection_caption()
        self.results_changed.emit()

    def filter_choices(self,key):
        if key=='warehouse': return WAREHOUSES
        if key=='coverage': return (*WAREHOUSES,'双仓')
        if key=='issue': return ('已核对','资料待核','身份待核')
        if self.data is None: return ()
        if key=='state':
            return {s.raw.get('商品状态') for p in self.data.products.values() for s in p.sites.values()}
        return self.data.choices.get(key,())

    def search(self):
        if self.data is None or self.filters.price_error:
            if self.filters.price_error:
                self.load_results(None,self.filters.price_error)
            return
        header = self.board.table.horizontalHeader()
        column = max(0, header.sortIndicatorSection() - self.board.first_data_column)
        descending = header.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
        catalog, spec, group, store = self.data, self.filters.query(), self.board.group(), self.store
        path = self.host.work_repository.path
        excluded = self.excluded_skus
        plan = self.joined.compile(self.joined.plan.tree)
        self.joined.plan = plan
        def operate(cancel):
            from joined_fields import catalog_result
            keys = catalog_search(catalog, spec, group, path, store, column, descending, cancel, excluded)
            return spec, catalog_result(catalog, keys, plan, spec, group, cancel)
        self.loader.submit(operate)

    def load_results(self, keys, error):
        if error:
            self.query_error = str(error)
            self.joined.fail(error)
            self.selection_caption()
            self.results_changed.emit()
            return
        self.query_pending = False
        self.query_error = ''
        self.spec, result = keys
        self.display_data = self.data
        current = self.board.current()
        self.joined.accept(result)
        self.keys = list(result.hits)
        self.in_scope = set(self.keys)
        self.pager.index = self.keys.index(current)//PAGE_SIZE if self.joined.plan and current in self.in_scope else 0
        self.render()
        if self.joined.plan and current and current not in self.in_scope:
            from PySide6.QtCore import QModelIndex
            self.board.table.setCurrentIndex(QModelIndex())
            self.joined.note('原定位商品已移出本次筛选')
            self.focus()

    def render(self):
        self.pager.total(len(self.keys))
        visible = self.pager.subset(self.keys)
        shown = self.display_data or self.data
        rows = [(sku, (('',) if self.picker and not self.single else ()) + display(shown.products[sku],self.spec))
                for sku in visible]
        self.board.replace(rows)
        column = self.board.table.horizontalHeader().sortIndicatorSection()-self.board.first_data_column
        if self.spec and (self.spec.price_order or column>=0 and COLUMNS[column][0] in ('hb_price','sd_price','price_hits')):
            self.board.proxy.sort(-1)
        self.results_changed.emit()

    def focus(self):
        sku = self.board.current()
        if self.board.summary:
            shown = self.display_data or self.data
            item = shown.products.get(sku) if shown else None
            self.board.summary.set_details(item.name if item else '商品资料', detail(item, shown) if item else ())
        self.focused.emit(sku or '')

    def activate(self, index):
        sku = self.board.row_key(index)
        if sku and self.single and not self.query_pending:
            self.added.emit(sku)
        elif sku and not self.picker:
            self.details()

    def details(self):
        sku = self.board.current()
        shown = self.display_data or self.data
        item = shown.products.get(sku) if shown else None
        if item:
            show_details(self, item, shown)

    def remember_selection(self):
        new_keys = self.checked - self.last_checked
        self.last_checked = set(self.checked)
        for sku in self.checked:
            if item := (self.data.products.get(sku) if self.data else None):
                self.known[sku] = item.name, item.unit
        for sku in self.known.keys() - self.checked:
            del self.known[sku]
        for sku in self.choice_specs.keys() - self.checked:
            del self.choice_specs[sku]
        spec = self.spec
        from product_catalog import outbound_filter
        if not self.query_pending and spec and (
                self.actual_scope and outbound_filter(spec) or
                spec.price_scope == pricing.ACTUAL and has_price_filter(spec)):
            for sku in new_keys & self.in_scope:
                self.choice_specs[sku] = spec

    def selection_caption(self, *_):
        self.remember_selection()
        prefix = '正在筛选…' if self.query_pending else f'当前筛选 {len(self.keys):,} 款'
        if self.query_error:
            prefix = f'查询失败 · 保留上次 {len(self.keys):,} 款，重试成功前不导出 · '+self.query_error
        if self.picker and not self.single and not self.query_pending:
            outside = len(self.checked - self.in_scope)
            prefix += f' · 已选 {len(self.checked):,} 款 · 筛选外 {outside:,} 款'
        self.result_note.update_text(prefix)

    def check_page(self):
        if not self.query_pending:
            self.check(self.pager.subset(self.keys))

    def check_all(self):
        if not self.query_pending:
            self.check(self.keys)

    def check(self, keys):
        self.checked.update(keys)
        self.board.model.selection_changed()
        self.results_changed.emit()

    def clear_checked(self):
        self.checked.clear()
        self.board.model.selection_changed()
        self.results_changed.emit()

    def paste(self):
        if not self.data:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle('粘贴商品编码')
        layout = QVBoxLayout(dlg)
        edit = QPlainTextEdit()
        edit.setPlaceholderText('编码之间用换行、空格或逗号分隔')
        layout.addWidget(edit)
        layout.addLayout(row(None, button('核对匹配', dlg.accept, True)))
        fit_dialog(dlg, 610, 465)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.match_codes(re.findall(r'[^,\s，;；]+', edit.toPlainText()))

    def choose_book(self):
        if not self.data:
            return
        path, _ = QFileDialog.getOpenFileName(self, '从 Excel 选择商品编码', '', 'Excel (*.xlsx)')
        if path:
            try:
                values = run(self, read_codes, (path,), '核对编码表')
                self.match_codes(values)
            except Cancelled:
                return
            except Exception as exc:
                QMessageBox.warning(self, '编码表读取待核', str(exc))

    def match_codes(self, values):
        if not self.data:
            return
        from product_strategy_ui import readonly_rows
        matched, missed, repeats, invalid = parse_codes(values, self.data.products)
        rows = [('匹配', sku, '目录已定位') for sku in matched]
        rows += [('未匹配', sku, '当前目录无此编码') for sku in missed]
        rows += [('重复', sku, f'{n} 次；选择时去重') for sku,n in repeats]
        rows += [('待核', sku, reason) for sku,reason in invalid]
        readonly_rows(self, '商品编码匹配结果', ('结果','原编码','说明'), rows,
                      f'匹配 {len(matched):,} 款 · 未匹配 {len(missed):,} 项 · 重复 {len(repeats):,} 个编码 · 异常 {len(invalid):,} 项',
                      (100, 180, 300))
        self.filters.set_batch(matched)
        if self.picker and not self.single:
            self.check(matched)

    def observations(self):
        if not self.data:
            return
        path, _ = QFileDialog.getOpenFileName(self, '选择已有的翱象补货建议（本窗口会话核对）', '', 'Excel (*.xlsx)')
        if path:
            try:
                run(self, self.manager.cache.observe, (path,), '核对商品编码、库存单位及条码')
                self.manager.schedule()
            except Cancelled:
                return
            except Exception as exc:
                QMessageBox.warning(self, '商品资料核对', str(exc))


def show_details(parent, product, catalog):
    from product_strategy_ui import readonly_rows
    columns = ('仓商品名称','仓条码','仓库存单位','商品状态','原始类目','模型分类','采购单价','基本售价',
               '最小出库量','标准装箱数量','颜色及规格','整箱／拆零','原始标签','是否必卖',
               '动态新品','静态新品','资料版本','成功更新时间')
    entries = []
    for wh in WAREHOUSES:
        site = product.sites.get(wh)
        meta = catalog.meta.get(wh, {})
        if not site:
            entries.append(['无该仓记录']+['—']*(len(columns)-1))
            continue
        raw = site.raw
        entries.append([value(raw.get('商品名称')),joined(site.barcodes),value(site.unit),
                        value(raw.get('商品状态')),joined(site.category),value(site.model),
                        value(site.price),value(raw.get('基本售价')),value(site.outbound),value(site.box),
                        value(raw.get('颜色及规格') or raw.get('商品规格')),value(site.packing),labels(site),
                        flag(site.must_sell),flag(site.dynamic),flag(site.static),meta['revision'],
                        meta.get('imported_at','—')])
    rows = list(zip(columns,*entries))
    root = [('已核商品条码',joined(product.barcodes),''),
            ('统一核对库存单位',value(product.unit),''),
            ('待核原因','；'.join(filter(None,(product.identity_issue,*product.issues))) or '已通过','')]
    if product.observation:
        proof = product.observation['evidence']
        root[1] = (root[1][0],root[1][1],'依据 '+proof['file'])
    readonly_rows(parent, product.name, ('来源字段',*WAREHOUSES), root+rows,
                  f'商品编码 {product.sku} · 公共资料日期 {catalog.day}', (180, 440, 450))


def read_codes(path, progress, cancel):
    import openpyxl
    with closing(openpyxl.load_workbook(path, read_only=True, data_only=False, keep_links=False)) as book:
        candidates = []
        for sheet in book:
            sheet.reset_dimensions()
            rows = sheet.iter_rows()
            title = next(rows, ())
            positions = [i for i, cell in enumerate(title) if text(cell.value) == '商品编码']
            if positions:
                candidates.append((positions, rows))
        if len(candidates) != 1 or len(candidates[0][0]) != 1:
            raise ValueError('请保留一个包含「商品编码」表头的工作表。')
        (index,), rows = candidates[0]
        output = []
        for row in rows:
            checkpoint(cancel)
            if index >= len(row) or row[index].value is None:
                continue
            if row[index].data_type in ('f','e'):
                raise ValueError(f'第 {row[index].row} 行的商品编码须保留实际文本值。')
            output.append(row[index].value)
        return output


def write_catalog(path, catalog, keys, progress, cancel):
    from uuid import uuid4
    from export_files import publish_new
    from xlsx_exports import stream_book, write_table
    target = Path(path).resolve()
    if target.exists() or target.suffix.lower() != '.xlsx':
        raise ValueError('请选择尚未存在的 .xlsx 文件')
    temporary = target.with_name('.商品目录-'+uuid4().hex+'.xlsx')
    try:
        with stream_book() as book:
            write_table(book, '统一目录', tuple(title for _,title,_ in COLUMNS),
                        (display(catalog.products[sku]) for sku in keys), cancel=cancel, row_count=len(keys))
            for wh in WAREHOUSES:
                rows = ((sku, site.raw.get('商品名称'), joined(site.barcodes), site.unit,
                         site.raw.get('分类'), site.model, site.price, site.raw.get('基本售价'),
                         site.outbound, site.box, site.raw.get('商品标签'), site.raw.get('商品状态'),
                         flag(site.must_sell), flag(site.dynamic), flag(site.static), catalog.meta[wh]['revision'],
                         site.purchase.source, site.purchase.status)
                        for sku in keys if (site := catalog.products[sku].sites.get(wh)))
                write_table(book, wh, ('商品编码','商品名称','本仓条码','本仓单位','原始类目','模型分类','采购单价',
                    '基本售价','出库箱规','标准装箱数','原始标签','商品状态','必卖','动态新品','静态新品','资料版本',
                    '采购价依据','采购价确认状态'),
                    rows, cancel=cancel)
            progress('保存商品目录')
            book.save(temporary)
        checkpoint(cancel)
        publish_new(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return str(target)


class CatalogPage(QWidget):
    configuration_route = 'product-catalog'

    def __init__(self, host):
        super().__init__(host)
        self.host = host
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        self.browser = Browser(host, self)
        self.export_button = button('导出筛选结果', self.export, True)
        self.browser.results_changed.connect(self.update_actions)
        tools = menu_button('资料维护', [
            ('重新读取本地资料', lambda: self.browser.manager.schedule(retry=True)),
            ('清除会话核对资料', self.clear_proof),
            ('聚水潭连接设置与原任务', lambda: host.open_catalog_sync()),
        ])
        heading(layout, '商品目录', (button('核对单位／条码', self.browser.observations), tools))
        layout.addWidget(self.browser, 1)
        layout.addLayout(row(label('目录覆盖以仓资料为准', 'muted'), None,
                             button('查看完整资料', self.browser.details),
                             menu_button('查看原表', [(w, lambda wh=w: self.open_source(wh)) for w in WAREHOUSES]),
                             button('更新记录', self.history), self.export_button))
        self.update_actions()

    def entered(self):
        self.browser.start()

    def update_actions(self):
        self.export_button.setEnabled(bool(self.browser.keys) and not self.browser.query_pending)

    def clear_proof(self):
        run(self, lambda progress, cancel: self.browser.manager.cache.clear_observations(), (), '清除会话核对资料')
        self.browser.manager.schedule()

    def open_source(self, warehouse):
        from portable_assets import resolve

        data = self.browser.data
        meta = data.meta.get(warehouse) if data else None
        path = resolve(meta['source_path']) if meta and meta.get('source_path') else None
        if path and path.is_file():
            opened = QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
            if opened:
                return
        QMessageBox.information(self, '查看原表', warehouse+'原始文件当前不可打开。')

    def history(self):
        from product_strategy_ui import readonly_rows
        def fetch(progress, cancel):
            return [(wh, entry['metadata']['imported_at'], entry['metadata']['revision'],
                     entry['metadata']['count'], Path(entry['metadata']['source_path']).name)
                    for wh in WAREHOUSES
                    for entry in self.host.catalog_repository.history_entries(wh, cancel)]
        try:
            rows = run(self, fetch, (), '读取双仓更新记录')
        except Cancelled:
            return
        except Exception as exc:
            QMessageBox.warning(self, '仓资料更新记录', str(exc))
            return
        readonly_rows(self, '仓资料更新记录', ('仓','成功发布时间','完整版本','有效商品数','原始资料'),
                      rows, '按仓保留已发布的资料版本。', (100, 160, 167, 100, 410))

    def export(self):
        if self.browser.query_pending or not self.browser.keys: return
        data, keys = self.browser.data, tuple(self.browser.keys)
        path, _ = QFileDialog.getSaveFileName(self, '导出当前筛选结果', '商品目录.xlsx', 'Excel (*.xlsx)')
        if path:
            try:
                result = run(self, write_catalog, (path, data, keys), '导出商品目录')
                self.host.status.setText('已导出商品目录 '+result)
            except Cancelled:
                return
            except Exception as exc:
                QMessageBox.warning(self, '商品目录导出', str(exc))
