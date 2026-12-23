"""Project fresh strategy evidence from retained raw inputs, never edit the source result."""
import sqlite3

import admission
from quantity_contract import default_outbound_step
from runtime_support import checkpoint
from supply_exceptions import checked, records


def prepare_routes(inventory, cancel):
    from strategy_sources import Sources
    from strategy_trial_inputs import expand
    from warehouse_catalog import route_store
    import store_consumables

    if not isinstance(inventory, Sources):
        return
    inventory.collect(cancel)
    heads = records(inventory.path, inventory.scope)
    if hasattr(inventory, 'supply_heads'):
        if inventory.supply_heads != heads:
            raise ValueError('分仓禁供已更新，请重新核对本次测算')
        return
    pending = {}
    for s, head in heads.items():
        checkpoint(cancel)
        if s not in inventory or inventory.selected[s]['kind'] == 'ax':
            continue
        original = inventory[s]
        settings = dict(original.get('effective_settings') or {})
        before = settings.pop('supply_exceptions', None)
        after = head if head['items'] else None
        if before == after:
            continue
        keys = checked(s, before).keys() | head['items'].keys()
        if not any(r['E'] in keys for r in original['rows']):
            continue
        if after:
            settings['supply_exceptions'] = after
        pending[s] = original, settings, keys
    if pending:
        parts, _ = inventory.strategy_inputs(pending, cancel)
    for s, (result, settings, keys) in pending.items():
        checkpoint(cancel)
        try:
            raw = expand(parts[s], s)
            if raw.get('blocked', {}).get(s) or not raw.get('warehouse_rows'):
                raise ValueError('缺少本店原仓资料')
            raw = route_store(raw, s, settings['supply_route'], settings.get('supply_exceptions'))
            if settings.get('admission'):
                raw = admission.apply(raw, s, settings['admission'], _trial_rows_only=True)
            changed = {}
            for row, meta in raw['normalized']:
                sku = row['E']
                if sku not in keys:
                    continue
                if sku in changed:
                    raise ValueError('本店商品重复')
                reasons = admission.default_exclusions(meta)
                if store_consumables.is_row(row, meta):
                    reasons.append(store_consumables.REASON)
                if reasons:
                    meta['execution_exclusions'] = reasons
                step = default_outbound_step(row.get('O')) if row['_source']=='资料匹配' else '待核箱规'
                changed[sku] = dict(row, _meta=meta, BD=1 if step=='/' else step)
            rows = [changed[r['E']] if r['E'] in keys else r for r in result['rows']]
            if any(a.get(k) != b.get(k) for a,b in zip(rows,result['rows']) for k in ('B','E','G','K','L','J')):
                raise ValueError('原销量、库存或店品身份不一致')
            inventory[s] = dict(result, rows=rows, effective_settings=settings)
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
            del inventory[s]
            inventory.problems[s] = '分仓禁供变化，需核对原仓资料 · ' + str(exc)[:100]
    inventory.supply_heads = heads
