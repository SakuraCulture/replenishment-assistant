"""Explicit store/SKU ranges and one draft shared by the four editing views."""
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from app_defaults import WAREHOUSES
from product_catalog import has_price_filter, matches_warehouse, outbound_filter, outbound_kind, price_sites
import product_catalog_price as pricing
from product_strategy_identity import row_units, unit_names
from product_strategies import active_range, grouped, has_bounds, pair_version, status
from result_semantics import work_eligible
from runtime_support import checkpoint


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


@dataclass
class Scope:
    stores: tuple = ()
    products: tuple = ()
    # None keeps a rectangular range lazy. Sparse scopes contain only accepted pairs.
    pairs: tuple | None = None
    warehouses: dict = field(default_factory=dict)
    unresolved: int = 0
    excluded: int = 0
    reasons: dict = field(default_factory=dict)
    revisions: dict = field(default_factory=dict)

    @property
    def theoretical(self):
        return len(self.stores)*len(self.products)

    @property
    def rows(self):
        return CombinationRows(self.stores,self.products) if self.pairs is None else self.pairs

    def __post_init__(self):
        self.store_set = frozenset(self.stores)
        self.product_set = frozenset(self.products)
        self.exact_pairs = frozenset(self.pairs) if self.pairs is not None else None

    def includes(self, pair):
        if self.exact_pairs is not None:
            return pair in self.exact_pairs
        return pair[0] in self.store_set and pair[1] in self.product_set

    def section(self, mode, key=None):
        if mode == 'pair':
            return (key,) if self.includes(key) else ()
        if mode == 'store':
            return tuple((key,sku) for sku in self.products if self.includes((key,sku)))
        if mode == 'sku':
            return tuple((store,key) for store in self.stores if self.includes((store,key)))
        return self.rows


def warehouse_evidence(store, result, wanted, catalog, cancel, reasons=None):
    """Use the retained ownership, catalog version, and exact SKU evidence."""
    confirmed = {}
    ambiguous = set()
    for n,row in enumerate(result.get('rows', ())):
        if n%256==0:
            checkpoint(cancel)
        sku, warehouse = row.get('E'),row.get('AU')
        if sku not in wanted or row.get('B') != store:
            continue
        site = catalog.products.get(sku)
        meta = row.get('_meta') or {}
        route = meta.get('routing') or {}
        if (warehouse not in WAREHOUSES or row.get('_source')!='资料匹配' or not work_eligible(row)
                or route.get('assigned')!=warehouse
                or not site or site.identity_issue or warehouse not in site.sites
                or site.sites[warehouse].quarantined
                or len(row_units(row) | unit_names((site.unit, site.sites[warehouse].unit))) > 1
                or not meta.get('product_revision')
                or meta['product_revision'] != catalog.meta[warehouse].get('revision')):
            if reasons is not None:
                reasons[store,sku] = ('地采或未匹配' if row.get('_source')!='资料匹配' else
                    '准入或执行受限' if not work_eligible(row) else
                    '供货仓不明' if warehouse not in WAREHOUSES or route.get('assigned')!=warehouse else
                    '缺档或身份待核' if not site or site.identity_issue or warehouse not in site.sites else
                    '仓档版本不一致' if not meta.get('product_revision') or meta.get('product_revision')!=catalog.meta[warehouse].get('revision') else
                    '单位或仓档待核')
            ambiguous.add(sku)
            continue
        if sku in confirmed and warehouse!=confirmed[sku]:
            ambiguous.add(sku)
            if reasons is not None:
                reasons[store,sku] = '供货仓不唯一'
        confirmed[sku] = warehouse
    return {sku:warehouse for sku,warehouse in confirmed.items() if sku not in ambiguous}


def check_actual(item, spec, warehouse):
    # Keep directory-level pricing scopes. When selecting by outbound size, all
    # warehouse predicates must hold together on the assigned route.
    site = item.sites[warehouse]
    if outbound_filter(spec):
        if site.raw.get('商品状态') == '禁用':
            return None, '准入或执行受限'
        if outbound_kind(site) == '非法出库量':
            return None, '非法出库量'
        if spec.warehouse in WAREHOUSES and spec.warehouse != warehouse or not matches_warehouse(site,spec):
            return False, warehouse+' · '+outbound_kind(site)+' · 出库或标签条件不符'
    if has_price_filter(spec):
        if spec.price_scope == pricing.ACTUAL and site.sale_price.amount is None:
            return None, '实际仓缺基本售价'
        if not price_sites(item,spec,actual=warehouse):
            return False, '售价或仓档条件不符'
    return True, ''


def read_scope(repo, stores, skus, specs, catalog, results, day, cancel):
    scope = Scope(stores,skus)
    wanted = frozenset(specs).intersection(skus)
    if wanted and stores:
        from strategy_sources import prepare
        prepare(results, cancel)
        actual, accepted, unresolved, excluded = {},[],0,0
        reasons, revisions = {},{}
        for store in stores:
            checkpoint(cancel)
            result = results.get(store)
            evidence = warehouse_evidence(store,result,wanted,catalog,cancel,reasons) if result and catalog else {}
            for sku in skus:
                if sku not in wanted:
                    accepted.append((store,sku))
                    continue
                warehouse = evidence.get(sku)
                if not warehouse:
                    reasons.setdefault((store,sku), '无该商品行' if catalog else '缺少仓档')
                    unresolved += 1
                    continue
                item = catalog.products[sku]
                match, why = check_actual(item,specs[sku],warehouse)
                if why:
                    reasons[store,sku] = why
                if match is None:
                    unresolved += 1
                elif match:
                    revisions[warehouse] = catalog.meta[warehouse]['revision']
                    accepted.append((store,sku))
                    actual[store,sku] = warehouse
                else:
                    excluded += 1
        scope = Scope(stores,skus,tuple(accepted),actual,unresolved,excluded,reasons,revisions)
    selected = set(skus)
    previous = grouped(p for p in repo.list(stores) if p['sku'] in selected) if stores and selected else {}
    floors = {pair:active_range(rows,day) for pair,rows in previous.items()}
    checkpoint(cancel)
    return scope,previous,floors


@dataclass
class Edit:
    fields: dict
    version: tuple
    unit: str
    warehouse: str = ''
    active: tuple = ()


def active_versions(policies, day):
    return tuple((entry['id'],entry['revision']) for entry in policies
                 if has_bounds(entry) and status(entry,day)=='生效中')


def assign(draft, targets, fields, old, catalog, warehouses, day, progress, cancel, total=None):
    fields = {key:format(Decimal(str(value)).normalize(),'f') if key in ('minimum','maximum') and value is not None
              else value for key,value in fields.items()}
    next_draft = dict(draft)
    for count,(store,sku) in enumerate(targets,1):
        if count%256==0:
            checkpoint(cancel)
            rows_progress = getattr(progress,'rows',None)
            if rows_progress and total:
                rows_progress(count,total)
        pair = store,sku
        existing = next_draft.get(pair)
        item = catalog.products.get(sku) if catalog else None
        version = existing.version if existing else pair_version(old.get(pair,()))
        unit = existing.unit if existing else item.unit if item else ''
        changes = {**(existing.fields if existing else {}), **fields}
        route = warehouses.get(pair,'') or (existing.warehouse if existing else '')
        active = existing.active if existing else active_versions(old.get(pair,()),day)
        next_draft[pair] = Edit(changes,version,unit,route,active)
    checkpoint(cancel)
    return next_draft


def make_requests(draft, rules, reason, overlay, progress, cancel):
    rows = []
    for n,(pair,edit) in enumerate(draft.items()):
        if n%256==0:
            checkpoint(cancel)
        store,sku = pair
        if not edit.version and not has_bounds(edit.fields) and edit.fields.get('enabled') is not False:
            continue
        disable = edit.fields.get('enabled') is False
        request = {'store':store, 'sku':sku, **edit.fields, 'pair_version':edit.version}
        if not disable or has_bounds(edit.fields):
            request.update(rules)
            if reason:
                request['reason'] = reason
            if edit.unit:
                request['unit'] = edit.unit
        if not overlay or disable:
            request['import_match'] = '修改' if disable else '自动'
            if (disable or 'start' not in rules and 'end' not in rules) and len(edit.active)==1:
                request['id'],request['expected'] = edit.active[0]
            elif disable and len(edit.active)!=1:
                # Existing explicit-ID validation rejects ambiguous or absent originals.
                request['import_match'] = '批量停用'
        rows.append(request)
    return rows


def common(values, unset='未设置'):
    seen = set()
    for value in values:
        seen.add(value)
        if len(seen)>1:
            return '混合值'
    if not seen:
        return '—'
    value, = seen
    return unset if value is None else str(value)


def draft_values(pairs, floors, draft):
    values = [set() for _ in range(5)]
    for pair in pairs:
        low,high = floors.get(pair,(None,None))
        edit = draft.get(pair)
        fields = edit.fields if edit else {}
        sample = (low,high,fields.get('minimum','未修改'),fields.get('maximum','未修改'),
                  '停用' if fields.get('enabled') is False else '调整' if edit else '未修改')
        for found,value in zip(values,sample):
            if len(found)<2:
                found.add(value)
        if all(len(found)==2 for found in values):
            break
    return tuple(common(found,unset) for found,unset in zip(values,('未设置','未限制','清除','清除','未修改')))
