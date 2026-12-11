"""The warehouse's original 门店耗材 category is reserved for material orders."""
from functools import lru_cache
from pathlib import Path


CATEGORY = '门店耗材'
REASON = '门店耗材仅可通过物料单处理'
GROUP = 'store_consumables'


def is_category(value):
    return str(value or '').strip() == CATEGORY


def is_row(row, meta=None):
    if meta is None:
        meta = row.get('_meta') or {}
    return bool(meta.get('store_consumable') or is_category(row.get('_category'))
                or is_category(meta.get('category')))


def catalog_codes(catalogs):
    return {sku for catalog in catalogs.values() for sku, item in catalog['items'].items()
            if is_category(item.get('分类'))}


@lru_cache(maxsize=8)
def _published_codes(folder, identities):
    """Use the same classifications while the published warehouse identities match."""
    from warehouse_catalog import Repository
    return frozenset(catalog_codes(Repository(folder).catalogs()))


def current_codes(path):
    from warehouse_catalog import Repository, WAREHOUSES
    repository = Repository(Path(path).resolve().parent)
    identities = tuple((tuple(file or ()), legacy) for file, legacy in
                       (repository.published_identity(warehouse) for warehouse in WAREHOUSES))
    return _published_codes(repository.folder, identities)


def require_document(db, head, skus, restricted=None):
    _require_clear(document_codes(db, head, skus, restricted=restricted), head['number'])


def document_codes(db, head, skus, *, restricted=None):
    from material_stock import is_material
    skus = set(skus)
    if not skus or is_material(db, head['oid']):
        return set()
    if restricted is None:
        path = db.execute('PRAGMA database_list').fetchone()[2]
        restricted = current_codes(path) if path else ()
    return skus.intersection(restricted).union(skus.intersection(head.get('store_consumable_skus', ())))


def require_allowed(skus, restricted, reference=''):
    _require_clear(set(skus).intersection(restricted), reference)


def _require_clear(blocked, reference):
    if blocked:
        blocked = sorted(blocked)
        sample = '、'.join(blocked[:8])
        if len(blocked) > 8:
            sample += f' 等 {len(blocked):,} 款'
        raise ValueError(f'{reference + " · " if reference else ""}{REASON}（{sample}）')
