"""Warehouse choices and immutable lists used by a daily replenishment calculation."""
import json
from datetime import date
from pathlib import Path

from app_defaults import WAREHOUSES
import new_product_focus as focus
import warehouse_newness as newness


STATIC = 'static'
DYNAMIC = 'dynamic'
LABELS = {STATIC: '静态清单', DYNAMIC: '动态识别'}
LEGACY_RULE = 'daily-new-product-source-v1'
RULE = 'daily-new-product-source-v2'
SOURCE_RULES = (LEGACY_RULE, RULE)
HISTORY = '当时新品清单'
MANUAL_DEFAULTS_FILE = 'new_product_defaults.json'


def load_manual_defaults(folder):
    path = Path(folder) / MANUAL_DEFAULTS_FILE
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    modes = data.get('modes') if isinstance(data, dict) and data.get('schema') == 1 else None
    if not isinstance(modes, dict) or any(wh not in WAREHOUSES or mode not in (STATIC, DYNAMIC)
                                         for wh, mode in modes.items()):
        raise ValueError('手工新品来源设置格式无效')
    return modes


def save_manual_default(folder, warehouse, mode):
    if warehouse not in WAREHOUSES or mode not in (STATIC, DYNAMIC):
        raise ValueError('请选择该供货仓的有效新品来源')
    modes = load_manual_defaults(folder)
    if modes.get(warehouse) != mode:
        from priority_list import atomic_json
        modes[warehouse] = mode
        atomic_json(Path(folder) / MANUAL_DEFAULTS_FILE, {'schema': 1, 'modes': modes})


def default_mode(catalog, profile):
    if profile and not newness.available(catalog or {}):
        return STATIC
    return DYNAMIC


def is_source_context(context):
    return bool(context and context.get('rule') in SOURCE_RULES)


def freeze(day, modes, profile, catalogs, *, rule=RULE):
    date.fromisoformat(day)
    if rule not in SOURCE_RULES:
        raise ValueError('无法识别冻结的新品分组规则')
    sources = {}
    for wh in WAREHOUSES:
        catalog = catalogs.get(wh) or {}
        mode = modes.get(wh, default_mode(catalog, profile))
        source = {'mode': mode, 'catalog_revision': catalog.get('revision')}
        sources[wh] = source
        if mode == STATIC:
            source['revision'] = profile['revision'] if profile else None
            if not profile:
                source['issue'] = '请先导入并确认采用运营静态清单，或确认空清单'
        elif mode == DYNAMIC:
            source.update(revision=catalog.get('revision'), members=[], pending={})
            if not newness.available(catalog):
                source['issue'] = '请核对归属仓全商品档案及首次入库日期列'
                continue
            for sku, item in catalog['items'].items():
                basis = newness.decide(newness.source(catalog, item), day)
                if basis['new']:
                    source['members'].append(sku)
                elif not basis['excluded_reason'] and (basis['issue'] or basis['screening_issue']):
                    source['pending'][sku] = basis['issue'] or basis['screening_issue']
            source['members'].sort()
        else:
            raise ValueError(wh + '新品来源无法识别')
    # Both warehouse references point to this single confirmed list.
    static = focus.validate(profile) if profile and any(s['mode'] == STATIC for s in sources.values()) else None
    return {'rule': rule, 'day': day, 'warehouses': sources, 'focus': static}


def require_static(context, warehouses):
    for wh in warehouses:
        source = context['warehouses'].get(wh, {})
        if source.get('mode') == STATIC and source.get('issue'):
            raise ValueError(wh + ' · ' + source['issue'])


def member_sets(context):
    shared = focus.members(context.get('focus'))
    return {wh: shared if s['mode'] == STATIC else set(s['members'])
            for wh, s in context['warehouses'].items()}


def classify(row, meta, context, members):
    wh, sku = row.get('AU'), row['E']
    if row.get('_source') != '资料匹配' or wh not in members:
        return
    source = context['warehouses'][wh]
    inbound = meta.get('warehouse_newness') or {}
    reason = (inbound.get('excluded_reason') or meta.get('new_product_exclusion') or
              newness.exclusion(row.get('S'), None, category=row.get('U')))
    if reason:
        state = '排除'
    else:
        reason = source.get('issue') or source.get('pending', {}).get(sku, '')
        if source['catalog_revision'] and source['catalog_revision'] != meta.get('product_revision'):
            reason = newness.UNLINKED
        state = '待核' if reason else '入选' if sku in members[wh] else '未入选'
    selected = {'mode': source['mode'], 'day': context['day'], 'revision': source['revision'],
                'warehouse': wh, 'state': state, 'reason': reason}
    # The signed row is also read on its own. Keep the original scope on older snapshots.
    if context['rule'] == RULE and source['mode'] == STATIC and state == '未入选':
        selected['allow_previous'] = True
    meta['new_product_source'] = selected


def list_rows(context, warehouse=None):
    if not is_source_context(context):
        return [['历史记录', '未留存分仓来源清单', '', '可查原商品依据和原关注清单']]
    rows = []
    for wh, source in context['warehouses'].items():
        if warehouse and wh != warehouse:
            continue
        static = source['mode'] == STATIC
        codes = sorted(focus.members(context.get('focus'))) if static else source['members']
        rows.append([wh, LABELS[source['mode']], context['day'], source['revision'] or '尚无版本'])
        rows.append(['清单款数', str(len(codes)), '', source.get('issue', '')])
        for sku in codes:
            rows.append(['入选', sku, wh, '运营已确认' if static else '仓龄 0 至 45 天'])
        for sku, reason in source.get('pending', {}).items():
            rows.append(['待核', sku, wh, reason])
    return rows


def historical_rows(result, profile, warehouse=None):
    context = result.get('effective_settings', {}).get('monthly_first_fill') or {}
    if is_source_context(context):
        return list_rows(context, warehouse)
    rows = [['历史记录', '旧版签发快照', '', '以下仅展示当时留存的依据']]
    profile = context.get('focus') or profile
    if profile:
        rows.append(['原运营关注清单', profile['name'], profile['month'], profile['revision']])
        rows.extend(['原关注编码', sku, '', '旧规则按归属仓有无首入库依据决定是否采用']
                    for sku in sorted(focus.members(profile)))
    for row in result['rows']:
        if warehouse and row.get('AU') != warehouse:
            continue
        basis = newness.for_row(row)
        if basis and basis['new']:
            rows.append(['原单仓新品', row['E'], basis['warehouse'], basis['day']])
    return rows
