"""Local prediction only. No acquisition, allocation, or changes to store settings."""
from pathlib import Path

from app_defaults import WAREHOUSES
from input_adapter import numeric
from runtime_support import checkpoint
from supply_exceptions import edit, filtered
from warehouse_catalog import Repository
from warehouse_routing import MATCHED, UNMATCHED, disabled_obstacle, select_demand_warehouse
from work_repository import Repository as Work


def predict(route, sku, banned, catalogs, pending):
    primary, secondary = route.get('primary'), route.get('secondary')
    if primary not in WAREHOUSES or secondary and (secondary == primary or secondary not in WAREHOUSES):
        return '待核', '请核对门店供货顺序'
    allowed = filtered(sku, primary, secondary, {sku: banned})
    if not allowed:
        return '地采', '本店可供货仓均已禁供'
    pairs = {}
    for w in allowed:
        if w not in catalogs or sku in pending[w]:
            return '待核', w + '资料不完整'
        raw = catalogs[w]['items'].get(sku)
        if raw is None:
            pairs[w] = {}, dict(match=UNMATCHED)
        else:
            step = raw.get('出库箱规')
            if step not in (None,'/') and str(step).strip():
                step = numeric(step) if numeric(step) is not None else step
            pairs[w] = (dict(O=1 if step=='/' else step, S=raw.get('商品状态'), V=numeric(raw.get('基本售价'))),
                        dict(match=MATCHED, warehouse_available=numeric(raw.get('可用数'))))
    target = allowed[0] if len(allowed)==1 else select_demand_warehouse(primary, secondary, pairs[primary], pairs[secondary])
    if pairs[target][1]['match'] == UNMATCHED:
        prefix = '、'.join(w for w in (primary, secondary) if w in banned)
        return '地采', (prefix+'禁供，' if prefix else '') + '、'.join(allowed)+'无此商品档案'
    if len(allowed)==2 and pairs[primary][0].get('S')=='禁用':
        reason=disabled_obstacle(pairs[primary],pairs[secondary])
        return target, '主仓商品禁用，'+(reason or '需求归属从仓')
    if pairs[target][0]['S'] == '禁用':
        return target, '商品禁用，仍排除'
    return target, '仅剩该仓，缺货不切仓' if len(allowed)==1 and secondary else '按原供货关系判断'


def preview(path, pairs, sites, release, progress=lambda _:None, cancel=None):
    progress('核对本地供货关系和仓资料')
    heads, lines = edit(path, pairs, sites, release, cancel=cancel)
    master = Repository(Path(path).parent)
    fallback = master.routes()
    defaults = Work.open_existing(path, read_only=True).stores()
    catalogs = master.catalogs()
    pending = {w:{r['商品编码'] for r in c.get('quarantined', ())} for w,c in catalogs.items()}
    rows = []
    for s,k,old,new in lines:
        checkpoint(cancel)
        route = defaults[s]['ui'] if s in defaults else fallback.get(s, {})
        order = ' → '.join(filter(None, [route.get('primary'), route.get('secondary')]))
        a, _ = predict(route,k,old,catalogs,pending)
        b, why = predict(route,k,new,catalogs,pending)
        kind = ('待核' if '待核' in (a,b) else '无变化' if a==b else
                '转地采' if b=='地采' else '转仓')
        name = next((c['items'][k].get('商品名称') for c in catalogs.values() if k in c['items']), '')
        rows.append((s,k,name or '',order or '待核','、'.join(old) or '无','、'.join(new) or '无',
                     a,b,kind,why if old!=new else '设置相同 · '+why))
    return heads, lines, rows
