"""Shared store lookup and read-only projections of supply and planned frequency."""
from collections import defaultdict
from contextlib import closing
from datetime import date
from decimal import Decimal
from pathlib import Path

from configuration_data import present
from stockout_schedule_queue import Queue
from store_profiles import FIELDS, TARGETS, select, target_value
from timed_task_plan import tasks_for
from work_repository import loads, read_connection


AXES = ('province', 'city', 'district', 'store_type', 'status', 'primary', 'frequency')
WEEKDAYS = '一二三四五六日'


def _schedules(path):
    queue = Queue(Path(path).parent).path
    if queue.is_file():
        with closing(read_connection(queue)) as db:
            for table in ('workbench_plans', 'replenishment_plans'):
                if present(db, table):
                    return [loads(raw) for raw, in db.execute(f'SELECT payload FROM {table}')]
    with closing(read_connection(path)) as db:
        if present(db, 'scheduled_arrangements'):
            return [loads(raw) for raw, in db.execute('SELECT payload FROM scheduled_arrangements')]
    return []


def schedule_scopes(path, plans):
    """Read only enabled restock occurrences and honor a schedule's saved store scope."""
    by_store = defaultdict(list)
    members = {key: value['stores'] for key, value in plans.items()}
    for schedule in _schedules(path):
        if not schedule.get('enabled'):
            continue
        is_weekly = schedule.get('kind') == 'weekly'
        sample = ([date(2024, 1, 1 + n) for n in schedule['weekdays']] if is_weekly
                  else [date.fromisoformat(schedule['date'])])
        for day in sample:
            if 'tasks' in schedule:
                presets = [task['presets'][str(day.weekday())] for _, task in tasks_for(schedule, day)
                           if task['kind'] == 'restock']
            else:
                presets = [{'id': schedule['plan_id']}]
            for choice in presets:
                scope = choice.get('stores', members.get(choice['id'], ()))
                for item in scope:
                    code = item['code'] if isinstance(item, dict) else item
                    by_store[code].append((schedule.get('name', ''), choice['id'],
                                           day.weekday() if is_weekly else day.isoformat(), schedule.get('time', '')))
    return by_store


def frequency(entries):
    days = {when for _, _, when, _ in entries if type(when) is int}
    if days:
        return f'每周 {len(days)} 天'
    return '一次性计划' if entries else '未设置'


def schedule_label(when, at):
    return f"{'每周' + WEEKDAYS[when] if type(when) is int else when} {at}".strip()


def roster(snapshot, *, schedules=None, active_strategies=()):
    schedules = schedules or {}
    blanks = {**dict.fromkeys(FIELDS, ''), 'template': None, 'target_basis': None, **dict.fromkeys(TARGETS)}
    profiles, directory, configs = (snapshot[key] for key in ('profiles', 'directory', 'configs'))
    directory_items = snapshot.get('directory_items', {})
    continuity = snapshot.get('continuity', {})
    known_local = sorted(c for c,item in continuity.items() if item.get('local'))
    keys = dict.fromkeys((*directory, *profiles, *configs, *known_local))
    state = snapshot.get('association', {})
    rows = {}
    for code in keys:
        identity = directory_items.get(code, {})
        profile = profiles.get(code, {})
        config = configs.get(code) or {}
        ui, preset = config.get('ui', {}), config.get('preset', {})
        plans = snapshot['plans'].get(code, ())
        primary, secondary = ui.get('primary'), ui.get('secondary')
        current = snapshot['templates'].get((profile.get('template') or {}).get('id'))
        reason = state.get('blocked') or state.get('errors', {}).get(code, '')
        local = continuity.get(code, {})
        rows[code] = {**blanks, **identity, **profile, 'code': code,
                      'identity_error':reason, 'enterprise':state.get('merchant',''),
                      'local_verified':bool(local.get('local')), 'local_basis':local.get('basis'),
                      'strategy_block':local.get('reason',''), 'local_sources':local.get('sources',()),
                      'identity_state':('身份冲突' if reason else '已确认' if code in directory else
                                        '本机历史已核实' if local.get('local') else
                                        '目录外待核' if directory else '沿用原资料'),
                      'name': profile.get('name') or directory.get(code) or config.get('name') or local.get('name') or code,
                      'directory_name': directory.get(code, ''), 'archived': code in profiles,
                      'outside': bool(directory) and code not in directory,
                      'primary': primary or '未设置', 'secondary': secondary,
                      'supply_state': ('双仓供货' if primary and secondary and primary != secondary else
                                       '单仓供货' if primary and not secondary else '供货待核'),
                      'frequency': frequency(schedules.get(code, ())),
                      'plan_names': {title for title, _ in plans},
                      'preset_name': '' if preset.get('implicit_default') else preset.get('name', ''),
                      'strategy': '已配置' if code in active_strategies else '未配置',
                      'current_template': current or profile.get('template') or {}}
    return rows


def matches(row, filters):
    return (all(not value or row.get(key) == value for key, value in filters.items() if key in AXES)
            and (not filters.get('supply_state') or row['supply_state'] == filters['supply_state'])
            and (not filters.get('plan') or filters['plan'] in row['plan_names'])
            and (not filters.get('preset_name') or filters['preset_name'] == row['preset_name'])
            and (not filters.get('strategy') or filters['strategy'] == row['strategy']))


def query(rows, filters):
    low = target_value('funds_target', filters.get('funds_min'))
    high = target_value('funds_target', filters.get('funds_max'))
    if low is not None and high is not None and Decimal(low) > Decimal(high):
        raise ValueError('库存资金区间的起点不得大于终点')
    terms = filters.get('query', '').casefold().split()
    filters = {k: v for k, v in filters.items() if k != 'query'}
    result = []
    for row in select(rows, filters):
        if terms and not all(term in f"{row['code']} {row['name']} {row['directory_name']}".casefold() for term in terms):
            continue
        if not matches(row, filters):
            continue
        if filters.get('goal_state'):
            count = sum(row[key] is not None for key in TARGETS)
            state = '全部已设置' if count == len(TARGETS) else '部分已设置' if count else '全部未设置'
            if filters['goal_state'] != state:
                continue
        if (low is not None or high is not None) and not _funds_in_range(row['funds_target'], low, high):
            continue
        result.append(row)
    return result


def _funds_in_range(value, low, high):
    if value is None:
        return False
    funds = Decimal(value)
    return (low is None or funds >= Decimal(low)) and (high is None or funds <= Decimal(high))
