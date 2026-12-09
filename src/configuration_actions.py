"""Shared entry points into the original configuration editors and previews."""
from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import QDialog, QPushButton, QTabWidget

import configuration_data as data
import parameter_maintenance as maintenance
import parameter_schema as schema
import restock_policy
import store_parameter_ui as imports
from business_ui import grid, run
from configuration_ui import fit_dialog
from interaction_ui import confirm, show_rows
from parameter_ui import ParameterDialog
from store_defaults import fallback_preset
from store_parameter_import import base, changes


FILE_TYPES = (
    ('完整门店参数', 'complete_parameters'),
    ('分仓周期', 'warehouse_cycles'),
    ('门店通用参数', 'common_parameters'),
    ('补货策略', 'store_policy'),
    ('供货关系', 'store_routes'),
    ('门店预算', 'store_budget'),
    ('旧版混合参数', 'store_parameters'),
)


def parameter_files(parent, host, selection, action, *, kinds=None, exports=True):
    from import_ui import download

    rows = []
    for title, kind in FILE_TYPES:
        if kinds is None or kind in kinds:
            rows.extend((
                ('导入'+title, lambda kind=kind: action(
                    lambda: imports.import_parameters(parent, host, kind=kind, available_only=True))),
                ('下载'+title+'模板', lambda kind=kind: download(parent, kind)),
            ))
    if exports:
        rows.append((None, None))
        for title, kind in (('补货参数', 'classified_parameters'), ('完整参数', 'complete_parameters'),
                            ('通用参数', 'common_parameters')):
            rows.append(('导出勾选门店'+title, lambda kind=kind: imports.export_parameters(
                parent, host, selection(), kind=kind)))
    return rows


def strategy_tabs(dialog, current=None, *, historical=False):
    """Keep the complete original parameter controls inside business-facing tabs."""
    tabs = dialog.tabs
    blocker = QSignalBlocker(tabs)
    dialog.setObjectName('configurationParameterEditor')
    tabs.setObjectName('configurationParameterTabs')
    tabs.tabBar().setObjectName('configurationParameterTabBar')
    pages = {tabs.tabText(index): tabs.widget(index) for index in range(tabs.count())}
    for index in reversed(range(tabs.count())):
        tabs.removeTab(index)

    def group(children):
        group = QTabWidget()
        group.setObjectName('configurationParameterTabs')
        group.tabBar().setObjectName('configurationParameterTabBar')
        group.setUsesScrollButtons(True)
        for name, child in children:
            group.addTab(child, name)
        group.currentChanged.connect(dialog.tab_changed)
        return group

    tabs.addTab(dialog.effective_now, '有效策略总览')
    tabs.addTab(dialog.warehouses, '分仓周期')
    tabs.addTab(group([('预测权重', dialog.weight_table), ('分类库存策略', dialog.profile_table)]), '分类预测与库存')
    tabs.addTab(pages['补货策略'], '策略开关')
    tabs.addTab(dialog.param_table, '高级参数')
    origins = [('覆盖关系', dialog.effective)]
    if current:
        before = base(dialog.preset)
        before['preset']['config'] = dialog.initial_config
        rows = list(changes(before, {**before, 'preset': current['preset']}))
        table, _ = grid(dialog, ('字段', '保存的默认值', '本次作业值'), rows)
        origins.append(('本次作业差异', table))
    tabs.addTab(group(origins), '来源与覆盖')
    evidence = [('固定规则', pages['固定规则'])]
    if dialog.readonly:
        evidence.append(('分类映射', dialog.mapping))
    if '导入来源（原表留档）' in pages:
        evidence.append(('原表留档', pages['导入来源（原表留档）']))
    tabs.addTab(group(evidence), '规则与原表')
    tabs.setUsesScrollButtons(True)
    dialog.effective_now.setHorizontalHeaderLabels([
        '参数', '当时留存值' if historical else '当前表单有效值', '适用范围', '取值说明',
    ])
    tabs.setCurrentIndex(0)
    dialog.help.setMaximumHeight(76)
    for table in (dialog.warehouses, dialog.param_table, dialog.weight_table, dialog.profile_table):
        table.verticalHeader().setMinimumSectionSize(max(30, dialog.fontMetrics().height()+13))
        table.verticalHeader().setDefaultSectionSize(max(32, dialog.fontMetrics().height()+14))
    del blocker
    dialog.tab_changed(0)
    fit_dialog(dialog, 1050, 730)


def view_preset(host, preset, *, historical=False):
    dialog = ParameterDialog(host, preset['config'], preset,
                             scope=data.preset_caption(preset), readonly=True, show_choices=False)
    strategy_tabs(dialog, historical=historical)
    dialog.exec()


def full_strategy(parent, host, code, *, readonly=False, current_only=False):
    base_snapshot = imports.capture(host, {'rows': [{'code': code}]})
    original = base_snapshot['saved'].get(code)
    current = base_snapshot['current'].get(code)
    if current_only and current is None:
        raise ValueError('本次作业尚未载入该门店')
    preset = current['preset'] if current_only else (original or {'preset':fallback_preset()})['preset']
    mapping_note = ''
    if not current_only:
        try:
            preset = data.effective(preset, maintenance.mapping_snapshot(host.work_repository.path))
        except ValueError as exc:
            # Review the saved values even if the shared mapping is awaiting unification.
            mapping_note = str(exc)
    config = preset['config']
    mode = '本次作业已采用 · ' if current_only else '门店长期默认 · '
    dialog = ParameterDialog(host, config, preset, scope='所选门店 · '+mode+code,
                             readonly=readonly, intent='plan', show_choices=False)
    strategy_tabs(dialog, current if not current_only else None)
    banner = dialog.layout().itemAt(0).widget()
    caption = '本次作业参数' if current_only else '门店长期默认'
    banner.setText(f'{caption} · {code}' + (' · 只读' if readonly else ' · 保存前核对字段差异'))
    if mapping_note:
        dialog.source_note.setText(mapping_note)
    for control in dialog.findChildren(QPushButton):
        if control.text() == '采用到计划表单':
            control.setText('预览字段变化')
    if dialog.exec() != QDialog.DialogCode.Accepted or readonly:
        return
    fields = maintenance.fields([config]) + maintenance.fields([config], 'common')
    edited = dialog.config
    patch = {field: maintenance.value(edited, field) for field in fields
             if maintenance.value(config, field) != maintenance.value(edited, field)}
    if config['exception'] != edited['exception']:
        patch[('启用一箱例外',)] = edited['exception']
    before_switches = restock_policy.values(config)
    for key, enabled in restock_policy.values(edited).items():
        if enabled != before_switches[key]:
            patch[(restock_policy.LABELS[key],)] = enabled
    if not patch:
        return
    payload = maintenance.selection_data([code], patch, base_snapshot['names'])
    scope = 'current' if current_only else 'defaults'
    review = imports.Preview(parent, host, payload, base_snapshot, scope, available_only=True)
    review.setWindowTitle('核对完整策略字段')
    if review.exec() == QDialog.DialogCode.Accepted:
        imports.commit(host, payload, base_snapshot, review.scope.currentData(), review.prepared,
                       persist=lambda records, expected: run(parent, imports.save_values,
                           (host.work_repository, records, expected), '保存门店补货策略', cancellable=False))


def configuration_history(parent, host, code):
    from settings_maintenance_ui import open_history
    open_history(parent, host, code=code)


def plan_action(host, action, plan=None):
    from replenishment_plan_ui import Library
    if host.worker:
        return
    dialog = Library(host, select=action == 'adopt')
    try:
        if plan:
            index = next((n for n, value in enumerate(dialog.values) if value['id'] == plan['id']), -1)
            if index < 0 or dialog.values[index]['revision'] != plan['revision']:
                raise ValueError('计划版本已变化，请刷新后再操作')
            dialog.table.selectRow(index)
        if action == 'new':
            dialog.edit(new=True)
        elif action == 'copy':
            dialog.edit(copying=True)
        else:
            getattr(dialog, action)()
        return dialog.result() == QDialog.DialogCode.Accepted
    finally:
        dialog.deleteLater()


def preset_action(host, action, item=None):
    from parameter_preset_ui import PresetLibrary
    if host.worker:
        return
    dialog = PresetLibrary(host, reorganized=True)
    try:
        if item:
            index = next((n for n, value in enumerate(dialog.values) if value['id'] == item['id']), -1)
            if index < 0 or dialog.values[index]['version'] != item['version']:
                raise ValueError('参数方案版本已变化，请刷新后再操作')
            dialog.table.selectRow(index)
        if action == 'copy':
            dialog.edit(True)
        else:
            getattr(dialog, action)()
    finally:
        dialog.deleteLater()


def copy_store_strategy(parent, host, code):
    from parameter_preset_ui import PresetLibrary
    record = host.work_repository.stores().get(code)
    if not record:
        raise ValueError('该门店尚无已保存参数')
    dialog = PresetLibrary(host, reorganized=True)
    try:
        dialog.edit(True, preset=record['preset'])
    finally:
        dialog.deleteLater()


def restore_version(parent, host, item):
    if confirm(parent, '恢复已停用参数方案', data.preset_caption(item)):
        latest = data.load_preset(host.work_repository.path, item)
        if not latest['archived']:
            raise ValueError('所选版本已可用，请刷新')
        host.work_repository.restore_preset(item['id'], item['version'])


def archive_version(parent, host, item, scopes):
    rows = [('门店默认', name) for name in scopes[0]] + [('补货计划', name) for name in scopes[1]]
    if rows:
        show_rows(parent, '当前方案的引用关系', ('引用位置', '对象'), rows,
                  '此方案仍被引用。请先处理引用关系，再停用版本。')
        return
    if confirm(parent, '停用参数方案版本', data.preset_caption(item)):
        host.work_repository.archive_preset(item['id'], item['version'])
