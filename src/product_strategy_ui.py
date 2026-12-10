"""Product strategy workspace, shared previews, and version history."""
from collections import Counter
from contextlib import ExitStack, closing
from decimal import Decimal
from functools import partial
from sqlite3 import Error as SqliteError

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QDialog, QFileDialog, QLineEdit, QMessageBox, QPushButton, QVBoxLayout, QWidget

from app_defaults import WAREHOUSES
from business_ui import grid, run
from configuration_ui import Tabs, fit_dialog, heading
from daily_desk import Brief, menu_button, row
from fulfillment_widgets import Metrics
from product_catalog_tasks import LatestRead, manager
from product_catalog_ui import Pager, summary_row
from product_catalog_price import BASIC_SALE_FIELD, Price, money, short_warehouse, valuation
from product_strategy_all import AllStrategies
from product_strategy_editor import SpecialEditor, time_text
from product_strategy_identity import SKU_UNIT, unit_label, unit_name, unit_names
from product_strategy_scope import ALL, PRODUCT, STORE, ScopeView
from runtime_support import Cancelled, checkpoint
from store_profiles import FIELDS, Repository as StoreRepository
from ui_controls import button, label
from work_repository import Conflict, read_connection, today
import product_strategies as policies
import product_strategies_io as spreadsheets

TAB = '商品经营策略'
VIEW_HEADERS = ('门店','门店编码','商品编码','商品名称','有效下限','有效上限','单位','命中策略与版本')
VIEW_WIDTHS = (145,92,106,174,85,85,64,322)


def set_widths(table, widths):
    table.reading_controller.apply()
    for column, width in enumerate(widths):
        table.setColumnWidth(column, width)


def readonly_rows(parent, title, headers, rows, note, widths):
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    layout = QVBoxLayout(dialog)
    layout.addWidget(label(title, 'consoleHeading'))
    layout.addWidget(Brief(note))
    table, model = grid(dialog, headers)
    set_widths(table, widths)
    table.horizontalHeader().setStretchLastSection(True)
    layout.addWidget(table, 1)
    pager = Pager()
    def render():
        pager.total(len(rows))
        model.replace(pager.subset(rows))
    pager.moved.connect(render)
    render()
    close = QPushButton('关闭')
    close.clicked.connect(dialog.reject)
    layout.addLayout(row(pager, None, close))
    fit_dialog(dialog, 1330, 610)
    dialog.exec()


def roster(path):
    snapshot = StoreRepository(path).snapshot()
    blank = dict.fromkeys(FIELDS, '')
    blank.update(template=None,target=None)
    stores = {code: {**blank,'name':name,'code':code} for code,name in snapshot['directory'].items()}
    for code, p in snapshot['profiles'].items():
        stores[code] = {**stores.get(code, blank), **p, 'code': code}
    # Keep existing configured stores eligible for maintenance when the directory is incomplete.
    for code, config in snapshot.get('configs', {}).items():
        stores.setdefault(code, {**blank, 'name': config.get('name') or code, 'code':code})
    return stores


def entry_label(entry):
    label_text = entry.get('name') or entry['sku']
    return f"{label_text} V{entry['revision']:03d}" if entry.get('revision') else label_text+'（本次预览）'


def newest_names(entries):
    return '、'.join(entry_label(p) for p in entries)


def effective_table(rows, stores):
    return [(stores.get(store, {}).get('name', store), store, sku, rules[0]['product'], *bounds,
             unit_label(unit_names(p.get('unit') for p in rules)), newest_names(rules))
            for store, sku, bounds, rules in rows]


def filing(path, target, sha, progress, cancel):
    from source_archive import export
    with closing(read_connection(path)) as db:
        return export(db, sha, target, cancel=cancel)


def open_for_store(host, code=None, *, new_scope=None):
    from configuration_home import open_view
    open_view(host,'parameters',TAB)
    page = host.configuration_scenes['parameters'].tabs.views[TAB]
    current = page.views.show_page(STORE)
    chosen = code or ((new_scope or (None,))[0])
    if chosen:
        current.preferred_scope = chosen
        current.roster()
    if new_scope and len(new_scope)>1:
        page.perform(lambda:page.special(new_scope))


PREVIEW_HEADERS = ('门店','商品','操作','单位','原指定下限／上限','新指定下限／上限',
                   '原有效区间','新有效区间','限制类型','实际生效期','重叠策略','经营原因','资料校验',
                   '商品编码','基本售价','计价依据及版本','原目标货值','新目标货值','目标货值变化')
PREVIEW_WIDTHS = (115,152,96,52,128,128,106,106,110,148,146,145,93,110,160,240,185,185,190)


def nature_change(pair):
    old = policies.nature(pair['before'],pair['upper_before'])
    new = policies.nature(pair['after'],pair['upper_after'])
    return new if old==new else f'{old} → {new}'


def price_evidence(catalog,sku,warehouse=''):
    item = catalog.products.get(sku) if catalog else None
    if not item:
        return ()
    return tuple((wh,item.sites[wh].sale_price,catalog.meta[wh].get('revision','')) for wh in
                 ((warehouse,) if warehouse else WAREHOUSES) if wh in item.sites)


def target_difference(pair, evidence):
    before = pair['before'],pair['upper_before']
    after = pair['after'],pair['upper_after']
    prices = evidence or (('',Price(label=BASIC_SALE_FIELD),''),)
    captions = ([],[],[],[],[])
    for w,price,revision in prices:
        prefix = short_warehouse(w)+' ' if w else ''
        captions[0].append(prefix+price.caption)
        captions[1].append(prefix+price.source+(f' · {revision}' if revision else ''))
        old,new = valuation(before,price),valuation(after,price)
        captions[2].append(prefix+' ／ '.join(old))
        captions[3].append(prefix+' ／ '.join(new))
        delta = []
        for left,right,old_text,new_text in zip(before,after,old,new):
            if left==right:
                delta.append('无变动')
            elif left is None or right is None:
                delta.append(f'{old_text} → {new_text}')
            elif price.amount is None:
                delta.append('暂不可计算')
            else:
                difference = (Decimal(str(right))-Decimal(str(left)))*price.amount
                delta.append(('+' if difference>0 else '')+money(difference))
        captions[4].append(prefix+' ／ '.join(delta))
    return tuple(' · '.join(values) for values in captions)


def preview_counts(proposal,catalog,context,cancel):
    counts = Counter(unchanged=context.get('clear_absent',0))
    bad_pairs = set()
    for row in proposal['notices']:
        pair = row['store'],row['sku']
        bad_pairs.add(pair)
        reason = row['reason']
        key = 'conflict' if '上下限冲突' in reason else 'unit' if (
            '库存单位' in reason or '商品身份' in reason) else 'error'
        counts[key] += 1
    changed_pairs = set()
    for row in proposal['changes']:
        values = row['values']
        changed_pairs.add((values['store'],values['sku']))
        counts['added' if row['before'] is None else 'updated'] += 1
    counts['changed'] = len(changed_pairs-bad_pairs)
    warehouses = context.get('warehouses',{})
    for index,row in enumerate(proposal['pairs']):
        if index%256==0:
            checkpoint(cancel)
        pair = row['store'],row['sku']
        if pair not in changed_pairs and pair not in bad_pairs:
            counts['unchanged'] += 1
    for i,(store,sku) in enumerate({(r.get('store'),r.get('sku')) for r in proposal['requests'] if r.get('sku')}):
        if i%256==0:
            checkpoint(cancel)
        prices = price_evidence(catalog,sku,warehouses.get((store,sku),''))
        counts['price'] += int(not prices or any(price.amount is None for _,price,_ in prices))
    return counts


def preview_change_rows(changes, pairs, stores, catalog=None, warehouses=None):
    for change in changes:
        old,new = change['before'],change['values']
        pair = pairs[new['store'],new['sku']]
        operation = ('新增临时策略' if new['end'] and pair['existing'] else '新增') if old is None else (
            '调整版本' if old['enabled'] == new['enabled'] else '恢复' if new['enabled'] else '停用')
        yield (stores.get(new['store'],{}).get('name',new['store']), new['product'], operation,unit_name(new.get('unit')) or SKU_UNIT,
               policies.range_text((old or {}).get('minimum'),(old or {}).get('maximum')),
               policies.range_text(new.get('minimum'),new.get('maximum')),
               policies.range_text(pair['before'],pair['upper_before']),
               policies.range_text(pair['after'],pair['upper_after']),
               nature_change(pair),time_text(new['start'],new['end']),
               newest_names(pair['overlap']) or '—',new['reason'],'已通过' if new['enabled'] else '保留历史资料',
               new['sku'],*target_difference(pair,price_evidence(catalog,new['sku'],
                   (warehouses or {}).get((new['store'],new['sku']),''))))


class Preview(QDialog):
    def __init__(self, workspace, proposal, errors, actor, *, imported=False, parent=None,
                 context=None, catalog=None, counts=None):
        super().__init__(parent or workspace)
        self.workspace, self.proposal = workspace, proposal
        self.context,self.catalog = context or {},catalog
        self.setWindowTitle('商品经营策略 · 配置差异预览')
        self.setObjectName('productStrategyPreview')
        self.errors = [*errors, *proposal['notices']]
        changes, pairs = proposal['changes'], proposal['pairs']
        self.pair_map = {(r['store'],r['sku']):r for r in pairs}
        layout = QVBoxLayout(self)
        metrics = Metrics(('涉及门店','涉及商品','将保存版本','待修正'), '本次策略配置差异')
        metrics.set({'涉及门店':f"{len({r['store'] for r in pairs}):,} 家",
                     '涉及商品':f"{len({r['sku'] for r in pairs}):,} 款",
                     '将保存版本':len(changes),'待修正':len(self.errors)})
        layout.addWidget(metrics)
        note = f"{proposal['day']} · 同日下限取最大值 · 上限取最小值 · {sum(bool(p['overlap']) for p in pairs):,} 个有重叠的组合"
        layout.addWidget(Brief(note))
        if context:
            layout.addWidget(Brief(
                f"已选 {context['stores']:,} 家 / {context['products']:,} 款 · 理论 {context['theoretical']:,} 组 · "
                f"实际 {context['actual']:,} 组 · 不符合 {context['excluded']:,} · 实际仓或售价待核 {context['unresolved']:,}"
                f" · 本次含选择外待改 {context['outside']:,} 组"))
            layout.addWidget(Brief(
                f"可变更 {counts['changed']:,} 组 · 新增 {counts['added']:,} · 修改 {counts['updated']:,} · "
                f"无变化 {counts['unchanged']:,} · 冲突 {counts['conflict']:,} · 单位或商品待核 {counts['unit']:,}"
                f" · 基本售价待核 {counts['price']:,} · 其他无法执行 {counts['error']:,}"))
        layout.addWidget(Brief('调整前后均按当前分仓基本售价估算。最低和最高目标货值分别按该仓门店售价乘以目标数量。'))
        self.table, self.model = grid(self, PREVIEW_HEADERS)
        self.table.setObjectName('productStrategyDiffTable')
        set_widths(self.table, PREVIEW_WIDTHS)
        self.table_views = menu_button('字段视图', (
            ('配置差异', lambda:self.columns(range(14))),
            ('基本售价与目标货值', lambda:self.columns((0,1,3,13,14,16,17,18))),
            ('基本售价依据', lambda:self.columns((0,1,3,13,14,15))),
            ('全部字段', lambda:self.columns(range(len(PREVIEW_HEADERS))))))
        layout.addLayout(row(None,self.table_views))
        self.columns(range(14))
        layout.addWidget(self.table, 1)
        self.quote_detail = label('', 'consoleNote')
        self.quote_detail.setWordWrap(True)
        self.quote_detail.hide()
        layout.addWidget(self.quote_detail)
        self.pages = Pager()
        self.pages.moved.connect(self.render)
        self.pages.total(len(changes))
        self.detail = Brief('选中一行可查看实际生效边界、经营原因与重叠策略。')
        layout.addLayout(summary_row(self.detail,self.pages))
        self.table.selectionModel().currentChanged.connect(self.focus)
        self.render()
        if self.errors:
            self.error_table, self.error_model = grid(self, ('原表行','门店编码','商品编码','待修正原因'))
            set_widths(self.error_table, (76,132,132,540))
            self.error_table.horizontalHeader().setStretchLastSection(True)
            layout.addWidget(self.error_table,1)
            error_pages = Pager()
            error_pages.total(len(self.errors))
            def render_errors():
                error_pages.total(len(self.errors))
                self.error_model.replace([(p['line'],p['store'],p['sku'],p['reason']) for p in error_pages.subset(self.errors)])
            error_pages.moved.connect(render_errors)
            render_errors()
            layout.addLayout(row(label('待修正记录','consoleHeading'),None,error_pages))
        self.actor = QLineEdit(actor)
        self.actor.setMaxLength(60)
        self.actor.setPlaceholderText('维护人员')
        self.save = button('确认保存策略', self.accept, True)
        self.save.setEnabled(bool(actor.strip() and changes and not self.errors))
        self.actor.textChanged.connect(lambda value:self.save.setEnabled(bool(value.strip() and changes and not self.errors)))
        controls = [button('补货影响预览', self.impact), None]
        if self.errors:
            controls.append(button('导出待修正记录', lambda:workspace.perform(lambda:workspace.export('errors',self.errors))))
        if changes and not self.errors:
            controls.extend([label('维护人员'),self.actor])
        controls.extend([button('返回修改',self.reject), self.save])
        layout.addLayout(row(*controls))
        if imported:
            layout.addWidget(Brief('保存后保留本次导入原件和原表行号。'))
        fit_dialog(self, 1450, 720)

    def columns(self, visible):
        visible = set(visible)
        self.quote_view = bool(visible.intersection((14,15,16,17,18)))
        for column, width in enumerate(PREVIEW_WIDTHS):
            self.table.setColumnHidden(column,column not in visible)
            if column in visible and self.table.columnWidth(column)<width:
                self.table.setColumnWidth(column,width)
        if hasattr(self,'quote_detail'):
            self.focus(self.table.currentIndex())

    def render(self):
        changes = self.proposal['changes']
        self.pages.total(len(changes))
        self.current_page = self.pages.subset(changes)
        self.model.replace(preview_change_rows(self.current_page,self.pair_map,self.workspace.stores,
                                              self.catalog,self.context.get('warehouses')))

    def focus(self, index, *_):
        valid = 0<=index.row()<len(self.current_page)
        self.quote_detail.setVisible(valid and self.quote_view)
        if valid:
            p = self.current_page[index.row()]['values']
            pair = self.pair_map[p['store'],p['sku']]
            timelines = ' · '.join(f'{day} {policies.range_text(*old)} → {policies.range_text(*new)}'
                                   for day,old,new in pair['range_changes'])
            fields = (timelines or '有效区间无变化', '经营原因 '+p['reason'], '重叠 '+(newest_names(pair['overlap']) or '无'))
            self.detail.update_text(' · '.join(fields))
            self.detail.setToolTip('\n'.join(fields))
            if self.quote_view:
                warehouse = self.context.get('warehouses',{}).get((p['store'],p['sku']),'')
                price,source,old,new,delta = target_difference(pair,price_evidence(self.catalog,p['sku'],warehouse))
                self.quote_detail.setText(f'基本售价  {price}\n原目标货值  {old}\n新目标货值  {new}\n货值变化  {delta}')
                self.quote_detail.setToolTip(source)

    def impact(self):
        from product_strategy_impact import preview
        host = self.workspace.host
        def show():
            rows = run(self, preview, (self.proposal, host.job_day, host.results), '核对已留存的补货影响依据')
            readonly_rows(self, '补货影响预览', ('门店','商品','库存资料日期','仓资料版本','库存位置','已超上限',
                          '允许新增空间','按箱规最多可补','超上限库存估值','上限估算说明',
                          '理论保障缺口','理论新增需求差额','估算新增货值','保障估算说明'),
                          [(*r[:4], *r[8:], *r[4:8]) for r in rows],
                          '使用留存的库存、有效在途和当时基本售价。金额为库存估值或理论变动，正式安排以实际作业为准。',
                          (95,115,124,135,88,92,102,112,110,180,108,112,114,190))
        self.workspace.perform(show)


def prepare_data(repo, cache, day, requests, stores, progress, cancel, *, context=None):
    checkpoint(cancel)
    old_by_id = {row['id']:row for row in repo.list(requests=requests)}
    product_ids = {r.get('sku') or old_by_id.get(r.get('id'), {}).get('sku') for r in requests}
    requires_catalog = any(r.get('enabled') is not False or not r.get('id') or
                           any(field in r and r[field] != old_by_id.get(r.get('id'), {}).get(field)
                               for field in ('minimum','maximum','name','reason','start','end'))
                           for r in requests)
    catalog = cache.load(day,progress,cancel,include_originals=context is not None) if requires_catalog else None
    if context is not None:
        # Read valuation evidence for stop-only previews without making it a prerequisite for stopping.
        catalog = catalog or cache.load(day,progress,cancel,include_originals=True)
    products = catalog.validation(product_ids) if catalog else {}
    proposal = repo.preview(requests, stores, products, day)
    signatures = catalog.signatures if requires_catalog and catalog else None
    baseline = proposal,products,signatures
    if context is None:
        return baseline
    return (*baseline,catalog,preview_counts(proposal,catalog,context,cancel))


def save_checked(repo,cache,proposal,stores,products,signatures,operator,source,progress,cancel):
    from app_defaults import WAREHOUSES
    from catalog_write_lock import acquire
    with ExitStack() as stack:
        if signatures is not None:
            for warehouse in WAREHOUSES:
                stack.enter_context(acquire(cache.repository.folder,warehouse,cancel))
            if cache.signatures() != signatures:
                raise Conflict('仓商品资料在预览后已变化，请重新核对。')
        return repo.save(proposal,stores,products,operator,source,progress,cancel)


class ProductStrategies(QWidget):
    def __init__(self, host):
        super().__init__(host)
        self.host, self.manager = host, manager(host)
        self.repo = policies.Repository(host.work_repository.path)
        self.day = today()
        self.stores = {}
        self.configured_stores = set()
        self.loader = LatestRead(self)
        self.loader.ready.connect(self.accept_roster)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0,0,0,0)
        layout.setSpacing(5)
        io = menu_button('导入／导出', [
            ('导入 Excel',lambda:self.perform(self.import_book)), ('下载维护模板',lambda:self.perform(lambda:self.export('template',()))),
            ('导出全部策略',lambda:self.perform(self.export_all)), ('导出当前范围',lambda:self.perform(self.export_scope)),
        ])
        heading(layout, '指定商品库存上下限', (button('批量专项配置',lambda:self.perform(self.special)),io))
        self.views = Tabs(self, ((STORE,lambda:ScopeView(self,by_store=True)), (PRODUCT,lambda:ScopeView(self,by_store=False)),
                                 (ALL,lambda:AllStrategies(self))))
        layout.addWidget(self.views,1)
        self.note = Brief()
        layout.addWidget(self.note)
        self.manager.loaded.connect(self.adopt_catalog)

    def perform(self, action):
        try:
            return action()
        except Cancelled:
            return None
        except (RuntimeError, ValueError, OSError, SqliteError) as exc:
            QMessageBox.warning(self,'商品经营策略',str(exc))
            return None

    def entered(self):
        self.day = today()
        self.read_stores()
        self.views.entered()
        if self.manager.data:
            self.adopt_catalog(self.manager.data)

    def read_stores(self):
        repo = self.repo
        self.loader.submit(lambda _: (roster(repo.path), repo.scoped_keys('store')))

    def accept_roster(self,data,error):
        if error:
            self.note.update_text('门店档案读取待核 · '+error)
            return
        self.stores,self.configured_stores = data
        for view in self.views.views.values():
            view.roster()

    def adopt_catalog(self,catalog):
        for view in self.views.views.values():
            view.catalog(catalog)

    def special(self, preselected=(), products=(), initial='uniform'):
        SpecialEditor(self,preselected,products,initial).exec()

    def review(self, requests, *, source=None, errors=(), parent=None, context=None):
        stores = self.stores
        parent = parent or self
        args = (self.repo,self.manager.cache,self.day,requests,stores)
        proposal,products,signatures,catalog,counts = run(
            parent,partial(prepare_data,context=context or {}),args,'核对指定商品库存上下限')
        actor = QSettings().value('productHoldingOperator','',str)
        dialog = Preview(self,proposal,errors,actor,imported=bool(source),parent=parent,
                         context=context,catalog=catalog,counts=counts)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return False
        operator = dialog.actor.text().strip()
        saved = run(parent,save_checked,(self.repo,self.manager.cache,proposal,stores,products,signatures,operator,source),
                    '保存商品经营策略')
        if not saved:
            return False
        QSettings().setValue('productHoldingOperator',operator)
        self.read_stores()
        for view in self.views.views.values():
            if view.isVisible():
                view.refresh()
        self.note.update_text(f'已保存 {len(saved):,} 条策略版本。后续作业按业务日期采用。')
        self.host.__dict__.pop('_product_holding_scope_cache',None)
        self.host.daily_desk.schedule()
        return True

    def import_book(self):
        path,_ = QFileDialog.getOpenFileName(self,'批量导入商品经营策略','','Excel (*.xlsx)')
        if path:
            requests, errors, source = run(self,spreadsheets.scan,(path,),'读取策略 Excel')
            if not requests and not errors:
                raise ValueError('维护表没有记录。')
            self.review(requests,source=source,errors=errors)

    def export_all(self):
        def fetch(progress,cancel):
            checkpoint(cancel)
            return self.repo.list()
        return self.export('all',run(self,fetch,(),'读取全部商品经营策略'))

    def export_scope(self):
        view = self.views.views.get(self.views.key)
        current = (view.rows() if self.views.key==ALL else
                   [view.matching[key][2] for key in view.in_filter if view.matching[key][2]]) if view else ()
        self.export('filtered',current)

    def export(self, mode, rows):
        filenames = {'template':'指定商品库存上下限维护模板','all':'全部商品经营策略','filtered':'筛选商品经营策略',
                     'effective':'当前有效库存上下限','errors':'商品经营策略待修正记录'}
        path,_ = QFileDialog.getSaveFileName(self, filenames[mode],filenames[mode]+'.xlsx','Excel (*.xlsx)')
        if path:
            value = run(self,spreadsheets.export,(path,mode,rows,self.day),'导出策略 Excel')
            self.note.update_text('已导出 '+value)

    def history(self, ident):
        def fetch(progress,cancel):
            checkpoint(cancel)
            return self.repo.history(ident)
        records = run(self,fetch,(),'读取策略历史版本')
        dlg = QDialog(self)
        dlg.setWindowTitle('商品经营策略 · 历史版本')
        layout = QVBoxLayout(dlg)
        headers = ('版本','操作','策略名称','下限','上限','库存单位','有效期','经营原因','维护人','时间','导入原件','单位依据')
        table, _ = grid(dlg, headers, [(f"V{p['revision']:03d}",p['action'],p['name'],p.get('minimum'),p.get('maximum'),unit_name(p.get('unit')) or SKU_UNIT,
                        time_text(p['start'],p['end']),p['reason'],p['operator'],p['saved'],
                        p.get('source',{}).get('name','—'),str(p.get('unit_evidence') or '—')) for p in records])
        set_widths(table,(73,68,150,76,76,76,172,160,88,141,138,256))
        layout.addWidget(table,1)
        def original():
            position = table.currentIndex().row()
            source = records[position].get('source') if position>=0 else None
            if source:
                target,_ = QFileDialog.getSaveFileName(dlg,'导出已留存的导入原件',source['name'],'Excel (*.xlsx)')
                if target:
                    run(dlg,filing,(self.repo.path,target,source['sha']),'导出原始维护表')
        layout.addLayout(row(None,button('导出所选版本的原件',lambda:self.perform(original)),button('关闭',dlg.reject)))
        fit_dialog(dlg,1320,550)
        dlg.exec()
