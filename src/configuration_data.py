"""Read projections of existing configuration records for the desktop UI."""
from collections import defaultdict
from contextlib import closing
from pathlib import Path

import admission
import admission_overview
import jst_auto_order_store
import parameter_maintenance
import parameter_schema
import payment_shop_names
import restock_policy
import store_defaults
import work_repository as wr


def shown(value):
    return '未设置' if value is None or value == '' else str(value)


def store_name(snapshot, code, states=None):
    return ((snapshot['profiles'].get(code) or {}).get('name')
            or snapshot['directory'].get(code)
            or (snapshot['configs'].get(code) or {}).get('name')
            or (states or {}).get(code, {}).get('name') or code)


def budget(ui):
    mode = ui.get('mode')
    if mode == 1:
        return '不限预算'
    if mode == 2:
        return f"{ui['amount']} 元" if ui.get('amount') not in (None, '') else '金额待核'
    return '未设置'


def supply(ui):
    return shown(ui.get('primary')) + ' / ' + (ui.get('secondary') or '无从仓')


def preset_caption(preset):
    return f"{preset['name']} · V{preset['version']:03d}"


def source(preset):
    if preset.get('implicit_default'):
        return '系统自动填写'
    if p := preset.get('parameter_source'):
        return p.get('kind', '') or '计划采用'
    if plan := preset.get('plan_source'):
        return f"补货计划 {plan['name']}"
    if preset.get('default_binding'):
        return '引用参数方案'
    return '门店自定义参数'


def effective(preset, mapping):
    """Delegate binding to the same helper used when preparing daily work."""
    if not preset:
        return None
    return parameter_maintenance.bind(preset, mapping)


def cycle(config, warehouse):
    value = config.get('warehouses', {}).get(warehouse)
    return f'{value[0]:g} + {value[1]:g} 天' if value and min(value) >= 0 else '待核'


def strategy_summary(config):
    result = [(warehouse + '周期', cycle(config, warehouse)) for warehouse in ('河北仓', '山东仓')]
    result.append(('库存目标概率', fmt_probability(config['parameters'].get('probability'))))
    result.append(('最低可售参考量', config['parameters'].get('minimum_reference_units')))
    result.append(('一箱例外', '开启' if config['exception'] else '关闭'))
    result.extend((restock_policy.LABELS[key], '开启' if value else '关闭')
                  for key, value in restock_policy.values(config).items())
    groups = config.get('weight_profiles', {})
    for name, weight in groups.items():
        if name == '无分类':
            continue
        result.append((name + '预测权重',
                       f"{weight['w1']:.0%} / {weight['w2']:.0%} / {1-weight['w1']-weight['w2']:.0%}"))
        params = parameter_schema.profile_values(config, name)
        from parameter_schema import HELP
        for key in ('moq_days', 'probability'):
            if key in params and key in HELP:
                value = fmt_probability(params[key]) if key == 'probability' else f'{params[key]:g} {HELP[key][1]}'
                result.append((name + ' · ' + HELP[key][0], value))
    return result


def fmt_probability(value):
    return f'{value:.0%}' if value is not None else '未设置'


def delivery_status(record):
    """Local contact completeness only. Platform binding is checked at order preview."""
    from jst_auto_order_template import CONTACT, MAX_CELL, cell_length, validate_phone

    if record is None:
        return '待补齐（未填写）'
    if not isinstance(record, dict) or not isinstance(record.get('values'), dict) or not record.get('version'):
        return '待核（记录异常）'
    values = record['values']
    missing = []
    for key, (_, title) in CONTACT.items():
        value = values.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            missing.append(title)
        elif not isinstance(value, str) or cell_length(value) > MAX_CELL:
            return f'待核（{title}）'
    if missing:
        fields = '、'.join(missing) if len(missing) <= 2 else f'{len(missing)} 项'
        return f'待补齐（缺{fields}）'
    try:
        validate_phone(values)
    except ValueError:
        return '待核（手机须为11位数字）'
    return '已完善'


def store_context(path, code):
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        registered = admission.snapshot(path, code, db=db)['record']
        # Keep an unreadable local record from obscuring the other warehouse.
        names, shop_errors, shipping = {}, {}, {}
        for wh in payment_shop_names.WAREHOUSES:
            try:
                records = payment_shop_names.records(db, store=code, warehouse=wh)
                shop = records.get(payment_shop_names.key(code, wh))
                names[wh] = shop['name'].strip() if shop else ''
                if shop and not shop['version']:
                    shop_errors[wh] = '店铺名称版本待核'
            except ValueError:
                shop_errors[wh] = '店铺名称记录异常，请核对'
            try:
                shipping[wh] = jst_auto_order_store.profile(db, code, wh)
            except ValueError:
                shipping[wh] = {}  # Invalid record, distinct from an absent profile (None).
    day = admission.today()
    qualifications = registered.get('qualification', {})
    refusals = registered.get('refusals', {})
    return {
        'qualification': qualifications,
        'qualification_state': admission_overview.qualification_state(qualifications, day),
        'refusals': sum(admission_overview.refusal_state(value, day) == '拒收中' for value in refusals.values()),
        'names': names,
        'shop_errors': shop_errors,
        'shipping': shipping,
    }


def present(db, table):
    return db.execute('SELECT 1 FROM sqlite_schema WHERE type=? AND name=?', ('table', table)).fetchone() is not None


def preset_catalog(path, snapshot, plans):
    """List versions and actual active references without decoding historical configurations."""
    with closing(wr.read_connection(path)) as db:
        entries = [{'id': pid, 'version': rev, 'name': name, 'archived': bool(archived)}
                   for pid, rev, name, archived in db.execute(
                       'SELECT id,version,name,archived FROM presets ORDER BY name,id,version DESC')]
    active = {}
    for item in entries:
        if not item['archived']:
            active.setdefault(item['id'], item['version'])
    lookup = defaultdict(list)
    for plan in plans:
        if plan.get('parameter_mode') == 'per_store_presets':
            for store in plan['stores']:
                if store.get('preset_id'):
                    lookup[store['preset_id']].append((plan['name'], store['code']))
    default_links = defaultdict(list)
    for code, record in snapshot['configs'].items():
        if binding := record['preset'].get('default_binding'):
            default_links[(binding['id'], binding['version'])].append(code)
    return entries, active, lookup, default_links


def load_preset(path, item):
    with closing(wr.read_connection(path)) as db:
        row = db.execute('SELECT name,config,archived FROM presets WHERE id=? AND version=?',
                         (item['id'], item['version'])).fetchone()
    if row is None:
        raise ValueError('参数方案版本已变化，请刷新')
    return {'id': item['id'], 'version': item['version'], 'name': row[0],
            'config': wr.loads(row[1]), 'builtin': False, 'archived': bool(row[2])}


def schedule_links(path):
    """Read existing schedule references, including installations awaiting legacy adoption."""
    from stockout_schedule_queue import Queue

    targets = defaultdict(set)
    queue = Queue(Path(path).parent).path
    canonical = False
    if queue.is_file():
        with closing(wr.read_connection(queue)) as db:
            if present(db, 'workbench_plans'):
                canonical = True
                for raw, in db.execute('SELECT payload FROM workbench_plans'):
                    item = wr.loads(raw)
                    for task in item.get('tasks', ()):
                        for choice in task.get('presets', {}).values():
                            if identity := choice.get('id'):
                                targets[identity].add(item['name'])
            elif present(db, 'replenishment_plans'):
                canonical = True
                for raw, in db.execute('SELECT payload FROM replenishment_plans'):
                    item = wr.loads(raw)
                    if identity := item.get('plan_id'):
                        targets[identity].add(item['name'])
    if not canonical:
        with closing(wr.read_connection(path)) as db:
            if present(db, 'scheduled_arrangements'):
                for raw, in db.execute('SELECT payload FROM scheduled_arrangements'):
                    item = wr.loads(raw)
                    if identity := item.get('plan_id'):
                        targets[identity].add(item['name'])
    return targets
