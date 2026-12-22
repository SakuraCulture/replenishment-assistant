"""Shared, read-only product index over successfully published warehouse data."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from admission import tags
from app_defaults import WAREHOUSES
from input_adapter import digest, identifier, numeric
from priority_list import CATALOG_TAG
from product_strategy_identity import WAREHOUSE_UNIT_FIELDS, codes, unit_name, unit_names, warehouse_refs
from quantity_contract import default_outbound_step
from runtime_support import checkpoint
from warehouse_catalog import CATALOG_DETAILS, CATALOG_IDENTITY_FIELDS
from work_repository import read_connection
import new_product_focus as focus
import product_catalog_price as pricing
import warehouse_newness as newness


def text(value):
    return '' if value is None else str(value).strip()


def first(row, *fields):
    return next((row[key] for key in fields if key in row and not newness.blank(row[key])), None)


def taxonomy(row):
    category = text(row.get('分类'))
    levels = tuple(text(first(row, label+'类目', label+'分类')) for label in ('一级', '二级', '三级'))
    if any(levels):
        return levels
    # Values such as “学习/办公用品” are whole category names in the source.
    return (category,) if category else ()


def optional_number(value):
    result = numeric(value)
    return result if result is not None and result >= 0 else None


@dataclass(slots=True)
class WarehouseProduct:
    raw: dict
    quarantined: bool
    category: tuple
    tags: frozenset | None
    unit: str
    barcodes: tuple
    model: str
    outbound: float | None
    box: float | None
    dynamic: bool | None
    static: bool | None
    dynamic_note: str
    purchase: pricing.Price = pricing.Price()
    sale_price: pricing.Price = pricing.Price(label=pricing.BASIC_SALE_FIELD)

    @property
    def price(self):
        return self.purchase.amount

    @property
    def must_sell(self):
        return CATALOG_TAG in self.tags if self.tags is not None else None

    @property
    def packing(self):
        return text(self.raw.get('属性1-整箱/拆零'))

    @property
    def kind(self):
        # A report's logistics mode (“整进整出”) does not identify the SKU type.
        value = text(self.raw.get('商品属性'))
        return value if value in ('组合商品', '组合装', '组合', '整箱商品', '整箱', '单品') else ''


@dataclass(slots=True)
class Product:
    sku: str
    name: str
    sites: dict
    unit: str
    barcodes: tuple
    identity_issue: str
    issues: tuple
    search: str
    observation: dict | None

    def issue_for(self, stored_unit):
        if self.identity_issue:
            return self.identity_issue
        stored_unit = unit_name(stored_unit)
        if self.unit and stored_unit and self.unit != stored_unit:
            return f'库存单位已从「{stored_unit}」变为「{self.unit}」，请核对后重新设定'
        statuses = [text(site.raw.get('商品状态')) for site in self.sites.values() if not site.quarantined]
        if statuses and all(value == '禁用' for value in statuses):
            return '各仓资料均标为禁用'
        return ''


@dataclass(frozen=True, slots=True)
class Query:
    search: str = ''
    exact: bool = False
    category: tuple = ()
    model: str = ''
    tags: frozenset = frozenset()
    excluded: frozenset = frozenset()
    tag_mode: str = 'any'
    coverage: str = ''
    warehouse: str = ''
    price: tuple = (None, None)
    price_scope: str = pricing.ANY
    price_state: str = ''
    price_high_open: bool = False
    price_order: str = ''
    price_basis: str = 'sale'
    box: tuple = (None, None)
    unit: str = ''
    outbound: tuple = (None, None)
    outbound_mode: str = ''
    packing: str = ''
    kind: str = ''
    attribute: str = ''
    state: str = ''
    batch: frozenset | None = None


def in_range(value, bounds):
    lower, upper = bounds
    if lower is None and upper is None:
        return True
    return value is not None and (lower is None or value >= lower) and (upper is None or value <= upper)


class Catalog:
    def __init__(self, publications, details, day, mapping, static_profile=None, observations=None,
                 signatures=None, errors=None, cancel=None):
        self.day = day
        self.signatures = signatures or {}
        self.errors = errors or {}
        self.static_profile = static_profile
        self.meta = {}
        self.products = {}
        barcode_products = defaultdict(set)
        from warehouse_catalog import metadata
        by_sku = defaultdict(dict)
        static_members = focus.members(static_profile) if static_profile else None
        for warehouse in WAREHOUSES:
            catalog = publications.get(warehouse)
            if not catalog:
                continue
            self.meta[warehouse] = metadata(catalog)
            legacy = details.get(warehouse, {})
            quarantined = catalog.get('quarantined', ())
            for pos, row in enumerate((*catalog['items'].values(), *quarantined)):
                if pos % 256 == 0:
                    checkpoint(cancel)
                sku = row['商品编码']
                record = {**row, **legacy[sku]} if sku in legacy else row
                retired = sku not in catalog['items']
                basis = newness.source(catalog, record) if not retired else None
                result = newness.decide(basis, day) if basis is not None else None
                note = (newness.MISSING_COLUMN if result is None else
                        result['excluded_reason'] or result['screening_issue'] or result['issue'])
                dynamic = (None if result is None or (note and not result['excluded_reason']) else result['new'])
                static = None if static_members is None or retired else (
                    sku in static_members and not newness.exclusion(record.get('商品状态'),
                        record.get(newness.VIRTUAL_CATEGORY), category=record.get('分类')))
                identity = warehouse_refs(record)
                model = text(record.get('补货模型分类')) or (
                    text(mapping.get(text(record.get('分类')))) if mapping else '')
                label_set = frozenset(tags(record['商品标签'])) if '商品标签' in record else None
                by_sku[sku][warehouse] = WarehouseProduct(
                    record, retired, taxonomy(record), label_set, identity.get('unit', ''),
                    tuple(identity.get('barcodes', ())), model,
                    optional_number(default_outbound_step(record.get('出库箱规'))), optional_number(record.get('标准装箱数量')),
                    dynamic, static, note)
        for pos, (sku, sites) in enumerate(by_sku.items()):
            if pos % 256 == 0:
                checkpoint(cancel)
            units = unit_names(site.raw.get(field) for site in sites.values() for field in WAREHOUSE_UNIT_FIELDS)
            barcodes = [set(site.barcodes) for site in sites.values() if site.barcodes]
            observed = (observations or {}).get(sku)
            if observed:
                units.update(unit_names(observed['units']))
                if observed['barcodes']:
                    barcodes.append(set(observed['barcodes']))
            identity = ''
            if len(units) > 1:
                identity = '同一商品编码的库存单位不一致'
            if all(site.quarantined for site in sites.values()):
                identity = '各仓原始档案均待核'
            ordered_sites = sorted(sites, key=lambda wh: self.meta[wh].get('imported_at',''), reverse=True)
            warehouse_names = [text(sites[wh].raw.get('商品名称')) for wh in ordered_sites]
            observed_name = (observed or {}).get('name','')
            name = next((label for label in warehouse_names if label and label != sku), observed_name or sku)
            all_barcodes = tuple(sorted(set().union(*barcodes)))
            for value in all_barcodes:
                barcode_products[value].add(sku)
            unit = next(iter(units)) if len(units) == 1 else ''
            pending = [str(site.raw['reason']) for site in sites.values() if site.quarantined]
            if len(barcodes) > 1 and not set.intersection(*barcodes):
                pending.append('各仓条码不同，按商品编码识别')
            if not all_barcodes:
                pending.append('商品条码未提供')
            if name == sku:
                pending.append('商品名称未提供')
            for warehouse, site in sites.items():
                if not any(site.category):
                    pending.append(warehouse+'类目未知')
                if site.tags is None:
                    pending.append(warehouse+'标签列未留存')
            self.products[sku] = Product(
                sku, name, sites, unit, all_barcodes, identity, tuple(dict.fromkeys(pending)),
                ' '.join([name, sku, *all_barcodes, *(text(site.raw.get('商品名称')) for site in sites.values())]).casefold(),
                observed)
        for matches in barcode_products.values():
            if len(matches) > 1:
                for sku in matches:
                    item = self.products[sku]
                    reason = '同一条码对应多个商品编码，按编码区分'
                    if reason not in item.issues:
                        item.issues = (*item.issues, reason)
        self.choices = defaultdict(set)
        for pos,item in enumerate(self.products.values()):
            if pos % 256 == 0:
                checkpoint(cancel)
            price_issues = []
            for warehouse,site in item.sites.items():
                issue = item.identity_issue or ('本仓商品档案待核' if site.quarantined else '')
                site.purchase = pricing.resolve_purchase(site.raw,item.unit,site.unit,identity_issue=issue)
                site.sale_price = pricing.basic_sale_price(site.raw,site.unit or item.unit)
                if site.sale_price.status!='verified':
                    price_issues.append(warehouse+('缺基本售价' if site.sale_price.status=='missing' else '基本售价待核'))
            item.issues = (*item.issues,*price_issues)
            if item.unit:
                self.choices['unit'].add(item.unit)
            for site in item.sites.values():
                if site.category:
                    self.choices['category'].add(site.category)
                self.choices['tags'].update(site.tags or ())
                for key in ('model', 'packing', 'kind'):
                    if value := getattr(site, key):
                        self.choices[key].add(value)
        self.waiting = sum(bool(p.identity_issue or p.issues) for p in self.products.values())

    def validation(self, keys):
        values = {}
        for sku in set(keys):
            if (item := self.products.get(sku)) is None:
                continue
            issue = item.identity_issue
            if not issue and self.errors.keys() & item.sites.keys():
                issue = '仓商品资料校验待核；请重读本地资料'
            evidence = {warehouse: self.meta[warehouse]['revision'] for warehouse, site in item.sites.items()
                        if site.unit}
            if item.observation and unit_names(item.observation['units']):
                evidence['翱象补货建议'] = item.observation['evidence']
            values[sku] = {'name':item.name, 'unit':item.unit, 'issue':issue, 'unit_evidence':evidence}
        return values

    def query(self, spec, *, configured=(), scope=None, cancel=None):
        result = []
        if spec.batch is not None:
            scope = spec.batch if scope is None else set(spec.batch).intersection(scope)
        terms = spec.search.casefold().split()
        exact = spec.search.strip().casefold()
        for pos, sku in enumerate(self.products if scope is None else scope):
            if pos % 256 == 0:
                checkpoint(cancel)
            item = self.products.get(sku)
            if item is None:
                continue
            if terms:
                if spec.exact and exact not in (value.casefold() for value in (sku, item.name, *item.barcodes)):
                    continue
                if not spec.exact and not all(term in item.search for term in terms):
                    continue
            if matches(item, spec, configured):
                result.append(sku)
        if spec.price_order:
            result = sort_prices(self,result,spec,cancel)
        return result


CONFIG_FIELDS = {'已配置':None,'未配置':None,'已配置下限':'minimum','已配置上限':'maximum'}


def has_price_filter(spec):
    return spec.price != (None,None) or bool(spec.price_state)


def price_sites(item, spec, *, actual=None, require_match=True):
    """The matching warehouses retain their own price, label and SKU evidence."""
    if spec.price_scope == pricing.ACTUAL and actual is not None:
        warehouses = (actual,)
    elif spec.price_scope in WAREHOUSES:
        warehouses = (spec.price_scope,)
    else:
        warehouses = WAREHOUSES
    sites = []
    for warehouse in warehouses:
        site = item.sites.get(warehouse)
        if site is None or spec.warehouse in WAREHOUSES and warehouse!=spec.warehouse:
            continue
        price = site.purchase if spec.price_basis == 'purchase' else site.sale_price
        if require_match and (not matches_warehouse(site,spec) or
                not pricing.matches(price,spec.price,spec.price_state,spec.price_high_open)):
            continue
        sites.append((warehouse,price))
    if require_match and spec.price_scope == pricing.BOTH and (
            len(sites)!=len(WAREHOUSES) or any(price.amount is None for _,price in sites)):
        return ()
    return tuple(sites)


def price_summary(prices, *, lack='暂无可核基本售价'):
    prices = tuple(prices)
    return ' / '.join(f'{pricing.short_warehouse(w)} {price.caption}' for w,price in prices) if prices else lack


def sort_prices(catalog, keys, spec, cancel=None, *, warehouse=None, descending=None):
    same = []
    missing = []
    effective = spec if warehouse is None else replace_price_scope(spec,warehouse)
    for i,sku in enumerate(keys):
        if i%256==0:
            checkpoint(cancel)
        item = catalog.products.get(sku)
        candidates = price_sites(item,effective,require_match=has_price_filter(spec) and warehouse is None) if item else ()
        prices = [price.amount for _,price in candidates if price.amount is not None]
        if prices:
            same.append((min(prices),sku))
        else:
            missing.append(sku)
    same.sort(key=lambda p:p[1])
    same.sort(key=lambda p:p[0],reverse=spec.price_order=='desc' if descending is None else descending)
    return [sku for _,sku in same]+sorted(missing)


def replace_price_scope(spec, warehouse):
    from dataclasses import replace
    return replace(spec,price_scope=warehouse,warehouse='')


def matches(item, spec, configured):
    sites = item.sites
    if spec.coverage == '双仓' and len(sites) != 2:
        return False
    if spec.coverage.startswith('仅') and (len(sites) != 1 or spec.coverage[1:] not in sites):
        return False
    if spec.coverage in WAREHOUSES and spec.coverage not in sites:
        return False
    if spec.attribute == '待核' and not (item.issues or item.identity_issue):
        return False
    if spec.attribute in CONFIG_FIELDS and (item.sku in configured) != (spec.attribute != '未配置'):
        return False
    if spec.unit and spec.unit != item.unit:
        return False
    if spec.warehouse == '两仓均命中' and len(sites) != 2:
        return False
    if spec.warehouse in WAREHOUSES:
        candidates = [sites[spec.warehouse]] if spec.warehouse in sites else []
    else:
        candidates = sites.values()
    check_all = spec.warehouse == '两仓均命中'
    if not (all if check_all else any)(matches_warehouse(site,spec) for site in candidates):
        return False
    return not has_price_filter(spec) or bool(price_sites(item,spec))


def outbound_kind(site):
    raw = site.raw.get('出库箱规')
    step = site.outbound
    if raw is None or isinstance(raw, str) and not raw.strip():
        return '空白按1'
    if isinstance(raw, bool) or step is None or not 0 < step <= 2**53-1:
        return '非法出库量'
    if step != int(step):
        return '小数步长'
    return '单件' if step == 1 else '箱规品'


def outbound_filter(spec):
    return bool(spec.outbound_mode or any(v is not None for v in spec.outbound))


def matches_warehouse(site, spec):
    if spec.outbound_mode:
        kind = outbound_kind(site)
        if kind != spec.outbound_mode and not (kind == '空白按1' and spec.outbound_mode == '单件'):
            return False
    if spec.category and site.category[:len(spec.category)] != spec.category:
        return False
    if spec.model and site.model != spec.model:
        return False
    if spec.state and site.raw.get('商品状态') != spec.state:
        return False
    if spec.packing and site.packing != spec.packing or spec.kind and site.kind != spec.kind:
        return False
    if not (in_range(site.box,spec.box) and in_range(site.outbound,spec.outbound)):
        return False
    if spec.tags or spec.excluded or spec.tag_mode == 'none':
        existing = site.tags
        if existing is None or existing & spec.excluded:
            return False
        if spec.tag_mode == 'none' and existing:
            return False
        if spec.tags and (not spec.tags <= existing if spec.tag_mode == 'all' else not spec.tags & existing):
            return False
    return {
        '必卖': site.must_sell is True, '非必卖': site.must_sell is False,
        '动态新品': site.dynamic is True, '静态新品': site.static is True,
    }.get(spec.attribute, True)


def parse_codes(values, available, cancel=None):
    counts = Counter()
    invalid = []
    for pos, value in enumerate(values):
        if pos % 256 == 0:
            checkpoint(cancel)
        sku, error = identifier(value)
        if error:
            invalid.append((text(value), error))
        else:
            counts[sku] += 1
    matched = tuple(sku for sku in counts if sku in available)
    unmatched = tuple(sku for sku in counts if sku not in available)
    duplicates = tuple((sku, count) for sku, count in counts.items() if count > 1)
    return matched, unmatched, duplicates, invalid


def category_mapping(path):
    with closing(read_connection(path)) as db:
        present = db.execute("SELECT 1 FROM sqlite_schema WHERE name='global_category_mapping'").fetchone()
        raw = db.execute('SELECT payload FROM global_category_mapping WHERE id=1').fetchone() if present else None
    if raw:
        from work_repository import loads
        return loads(raw[0])['mapping']
    from parameter_maintenance import mapping_snapshot
    return mapping_snapshot(path)['mapping']


def old_details(catalog, cancel):
    """Use only the original file with the published checksum for older caches."""
    field_names = (*CATALOG_DETAILS,*CATALOG_IDENTITY_FIELDS) if 'catalog_details' not in catalog else pricing.CATALOG_FIELDS
    if 'catalog_details' in catalog and catalog.get('purchase_price_fields'):
        return {}
    from portable_assets import resolve
    import openpyxl
    path = resolve(catalog.get('source_path') or '')
    expected = catalog.get('source_sha256')
    if not expected or not path.is_file():
        return {}
    if digest(path) != expected:
        raise ValueError('原表校验值变化；沿用已发布字段')
    extras = {}
    with closing(openpyxl.load_workbook(path, read_only=True, data_only=True, keep_links=False)) as book:
        sheet = book[catalog['sheet']]
        sheet.reset_dimensions()
        rows = sheet.values
        headers = next(rows, ())
        keys = [(index, text(h)) for index, h in enumerate(headers) if text(h) in field_names]
        duplicates = {field for field, count in Counter(field for _, field in keys).items() if count > 1}
        keys = [(index, field) for index, field in keys if field not in duplicates]
        if keys:
            code_column = [text(h) for h in headers].index('商品编码')
            for position, row in enumerate(rows):
                if position % 256 == 0:
                    checkpoint(cancel)
                if code_column >= len(row):
                    continue
                sku, error = identifier(row[code_column])
                if error or sku not in catalog['items']:
                    continue
                values = {field: newness.json_cell(row[index]) for index, field in keys
                          if index < len(row) and not newness.blank(row[index])}
                if values:
                    extras[sku] = values
    if digest(path) != expected:
        raise ValueError('读取期间原表变化；沿用已发布字段')
    return extras


class Cache:
    """One in-process index. warehouse_catalog persists and publishes all warehouse data."""
    def __init__(self, repository, path):
        self.repository = repository
        self.path = Path(path)
        self.focus_repository = focus.Repository(repository.folder)
        self.lock = Lock()
        self.publications = {}
        self.stamps = {}
        self.details = {}
        self.pending_details = set()
        self.errors = {}
        self.source_errors = {}
        self.observations = {}
        self.observation_revision = 0
        self.key = None
        self.value = None

    def signatures(self):
        from sqlite3 import Error as SqliteError
        values = {}
        for warehouse in WAREHOUSES:
            try:
                values[warehouse] = self.repository.published_identity(warehouse)
            except (OSError, ValueError, SqliteError) as exc:
                values[warehouse] = ('无法读取',str(exc))
        return values

    def load(self, day, progress=lambda _: None, cancel=None, *, retry=False, include_originals=True):
        from sqlite3 import Error as SqliteError
        with self.lock:
            checkpoint(cancel)
            signatures = self.signatures()
            for warehouse, signature in signatures.items():
                if signature[0] == '无法读取':
                    self.errors[warehouse] = signature[1]
                    self.stamps[warehouse] = signature
                    continue
                if warehouse in self.stamps and signature == self.stamps[warehouse] and not retry:
                    continue
                progress('读取'+warehouse+'最近成功发布资料')
                try:
                    head = self.repository.snapshots((warehouse,))[0].get(warehouse)
                except (OSError, ValueError, SqliteError) as exc:
                    self.errors[warehouse] = str(exc)
                else:
                    if head is None and warehouse in self.publications:
                        self.errors[warehouse] = '本地有效资料文件不可用，保留上次已读资料'
                    else:
                        self.errors.pop(warehouse, None)
                        if head:
                            self.publications[warehouse] = head
                            self.source_errors.pop(warehouse, None)
                            self.details[warehouse] = {}
                            self.pending_details.discard(warehouse)
                            if 'catalog_details' not in head or not head.get('purchase_price_fields'):
                                self.pending_details.add(warehouse)
                self.stamps[warehouse] = signature
            if include_originals:
                for warehouse in sorted(self.pending_details):
                    progress('校验'+warehouse+'已发布原表并补读扩展字段')
                    try:
                        self.details[warehouse] = old_details(self.publications[warehouse], cancel)
                    except (OSError, ValueError, KeyError) as exc:
                        self.source_errors[warehouse] = str(exc)
                    self.pending_details.discard(warehouse)
            focus_error = ''
            try:
                recent = self.focus_repository.load()
            except (OSError, ValueError, KeyError) as exc:
                recent = None
                focus_error = str(exc)
            mapping_error = ''
            try:
                mapping = category_mapping(self.path)
            except (OSError, ValueError, KeyError, SqliteError) as exc:
                mapping = None
                mapping_error = str(exc)
            key = (day, tuple(self.stamps.items()), tuple(self.errors.items()), tuple(self.source_errors.items()),
                   (recent or {}).get('revision'), focus_error, mapping, mapping_error, self.observation_revision,
                   tuple(sorted(self.pending_details)))
            if self.key != key or retry:
                progress('建立商品名称、类目与分仓标签索引')
                new = Catalog(self.publications, self.details, day, mapping, recent, self.observations,
                              dict(self.stamps), dict(self.errors), cancel)
                new.source_errors = dict(self.source_errors)
                new.focus_error = focus_error
                new.mapping_error = mapping_error
                new.enrichment_pending = bool(self.pending_details)
                self.value, self.key = new, key
            return self.value

    def observe(self, path, progress, cancel):
        from file_intake import check_file
        progress('读取翱象补货建议中的真实单位和条码')
        result = check_file(0, str(path), cancel=cancel)
        if result['report']['error']:
            raise ValueError(result['report']['error'])
        observed = {}
        for pos, ((store, sku), entry) in enumerate(result['staged']):
            if pos % 256 == 0:
                checkpoint(cancel)
            row = entry['values']
            if identifier(row.get('商品编码')) != (sku, None):
                continue
            unit = unit_name(row.get('基础单位'))
            barcodes = codes(row.get('商品条码')) | codes(row.get('条码'))
            name = text(row.get('商品名称'))
            if not unit and not barcodes and not name:
                continue
            data = observed.setdefault(sku, {'units':set(), 'barcodes':set(), 'stores':set(), 'days':set(), 'names':set()})
            if name and name != sku:
                data['names'].add(name)
            if unit:
                data['units'].add(unit)
            data['barcodes'].update(barcodes)
            data['stores'].add(store)
            data['days'].update(result['report']['verified_stores'][store]['days'])
        if not observed:
            raise ValueError('这份补货建议中没有可核对的库存单位或商品条码')
        for data in observed.values():
            names = data.pop('names')
            data['name'] = next(iter(names)) if len(names) == 1 else ''
            data['evidence'] = {'file': Path(path).name, 'sha256':result['hash'],
                                'stores':sorted(data.pop('stores')), 'dates':sorted(data.pop('days'))}
        with self.lock:
            self.observations = observed
            self.observation_revision += 1
        return len(observed)

    def clear_observations(self):
        with self.lock:
            self.observations = {}
            self.observation_revision += 1
