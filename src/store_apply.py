"""Publish a prepared change set on the UI thread, or restore the entire previous view."""
import copy
import logging
from pathlib import Path
from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import QTableWidgetItem
import parameter_maintenance as pm
import parameter_schema
import replenishment_plans as plans


def show_reports(host):
    files = (host.loaded or {}).get('intake', {}).get('files', ())
    table = host.file_report
    table.setRowCount(len(files))
    for i, item in enumerate(files):
        origin = item.get('source') or '已核验快照'
        values = [Path(item['path']).name, item.get('rows', '—'), item.get('stores', '—'),
                  item.get('error') or origin]
        for j, value in enumerate(values):
            cell = QTableWidgetItem(str(value))
            cell.setToolTip(item['path'])
            table.setItem(i, j, cell)


def _add(host, codes, counts):
    if not codes:
        return
    saved = host.work_repository.stores()
    removed = host.work_repository.removed_store_config_codes()
    mapping = pm.mapping_snapshot(host.work_repository.path)
    if mapping['conflict']:
        raise ValueError('全局分类映射冲突，请先核对门店参数，原作业仍可查看')
    budgets, routes = host.repository.budgets(), host.catalog_repository.routes()
    for code in codes:
        host.add_store_controls(code, host.loaded['stores'][code], len(host.store_widgets),
                                *counts[code], budgets, routes)
        if code in saved:
            item = saved[code]
            host.saved_store_defaults[code] = item
            preset = copy.deepcopy(item['preset'])
            parameter_schema.validate(preset['config'])
            host.store_presets[code] = preset
            host.overrides[code] = copy.deepcopy(preset['config']['warehouses'])
            host.set_store_ui(code, item['ui'])
        elif code in removed:
            host.set_store_ui(code, dict(primary=None, secondary=None, mode=0, amount=''))
        host.store_presets[code] = pm.bind(host.preset_for(code), mapping)
        host._store_parameter_origins[code] = host.current_parameter_record(code)
        if host.active_plan:
            from workbench_actions import plan_record
            record = plan_record(host.active_plan, host.current_parameter_record(code), mapping, code)
            host.store_presets[code] = record['preset']
            host.overrides[code] = copy.deepcopy(record['preset']['config']['warehouses'])
            host._store_parameter_origins.pop(code, None)
            host.store_widgets[code]['check'].setChecked(True)
        host.refresh_parameter_label(code)


def _publish(host, result, pending, epochs):
    codes = set(result['codes'])
    old = set(host.store_widgets)
    loaded = result['loaded']
    if old - set(loaded['stores']) or set(loaded['stores']) - old - codes:
        raise ValueError('原作业范围已变化，请回到原批次继续')
    # Preserve all immutable rows, result references, budgets, reviews, and signed documents.
    # Only UI containers and changed state entries are copied.
    host.loaded = dict(loaded, stores=plans.ordered(loaded['stores'], host.active_plan)
                       if host.active_plan else loaded['stores'])
    host.states = dict(host.states)
    host.store_widgets = {s: dict(w) for s, w in host.store_widgets.items()}
    host.default_by_store = {**host.default_by_store, **result['defaults']}
    for attr in ('saved_store_defaults', 'overrides', 'store_presets', '_store_parameter_origins'):
        setattr(host, attr, dict(getattr(host, attr, {})))
    host.deletion_generations = {**getattr(host, 'deletion_generations', {}), **epochs}
    for code in result['codes']:
        name = loaded['stores'][code]
        # Keep prior results for comparison/adjustment review, but invalidate execution
        # through the same state guard used by parameter changes.
        host.states[code] = dict(name=name, state='待重算' if code in host.results else '未运行',
                                 error='本店资料已更新，请重新计算' if code in host.results else '')
        if code in old:
            count, local = result['counts'][code]
            host.store_widgets[code].update(rows=count, local=local, name=name, blocked=0)
    _add(host, [s for s in result['codes'] if s not in old], result['counts'])
    host.states = {s: host.states[s] for s in host.loaded['stores']}
    host.store_widgets = {s: dict(host.store_widgets[s], row=i) for i, s in enumerate(host.states)}
    if getattr(host, '_calculation_input', None) is not None:
        host._calculation_input = host.loaded
        host._calculation_settings = {s: v for s, v in host._calculation_settings.items() if s not in codes}
        host._calculation_prepared = host._calculation_prepared - codes
        host._calculation_uncertain = getattr(host, '_calculation_uncertain', set()) - codes
    if host.current_store in codes:
        host.result = None
        host.dirty = True
    with QSignalBlocker(host.sales):
        host.sales.paths = list(dict.fromkeys([*host.loaded['sales'], *pending]))
        host.sales.refresh()


def publish(host, result, pending, epochs, commit):
    tracked = ('loaded', 'states', 'store_widgets', 'default_by_store', 'saved_store_defaults',
               'overrides', 'store_presets', '_store_parameter_origins', 'deletion_generations',
               '_calculation_input', '_calculation_settings', '_calculation_prepared', '_calculation_uncertain', 'result', 'dirty')
    previous = {name: getattr(host, name, None) for name in tracked}
    paths = host.sales.paths
    initial, hydrating = host.initializing, host._hydrating
    host._hydrating = True
    try:
        host.initializing = True
        _publish(host, result, pending, epochs)
        host.initializing = False
        host.selection_changed(changed=set(result['codes']))
        plans.refresh(host)
        show_reports(host)
        host.refresh_tables()
        host.update_controls()
        commit()
    except Exception:
        for name, value in previous.items():
            setattr(host, name, value)
        host.sales.paths = paths
        host.initializing = False
        try:
            with QSignalBlocker(host.sales):
                host.sales.refresh()
            plans.refresh(host)
            show_reports(host)
            host.refresh_store_rows()
            host.refresh_tables()
            host.update_controls()
        except Exception:
            logging.exception('恢复原作业显示时出错')
        raise
    finally:
        host.initializing, host._hydrating = initial, hydrating
    host.touch()
