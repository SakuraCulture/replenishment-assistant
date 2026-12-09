"""Routes into the configuration workspaces and compatibility tools."""
from PySide6.QtWidgets import QDialog, QVBoxLayout

from ui_controls import button, label


def open_view(host, route, tab=None):
    if route not in host.configuration_scenes:
        if route == 'parameters':
            from configuration_strategy_ui import StrategyPage
            page = StrategyPage(host)
        elif route == 'product-catalog':
            from product_catalog_ui import CatalogPage
            page = CatalogPage(host)
        elif route == 'admission':
            from configuration_admission_ui import AdmissionPage
            page = AdmissionPage(host)
        else:
            from configuration_plans_ui import PlansPage
            page = PlansPage(host)
        host.configuration_scenes[route] = page
        host.sections.addWidget(page)
    page = host.configuration_scenes[route]
    host.show_section(host.sections.indexOf(page))
    if tab:
        page.tabs.show_page(tab)
    else:
        page.entered()


def maintenance_tools(host):
    dialog = QDialog(host)
    dialog.setObjectName('configurationMaintenance')
    dialog.setWindowTitle('配置高级维护')
    layout = QVBoxLayout(dialog)
    layout.addWidget(label('配置高级维护', 'section'))

    def execute(action):
        dialog.accept()
        action()

    layout.addWidget(button('旧版参数设置', lambda: execute(lambda: host.show_section(4))))
    layout.addWidget(button('恢复已停用参数方案', lambda: execute(
        lambda: __import__('settings_maintenance_ui').restore_presets(host, host))))
    layout.addWidget(label('开发测试', 'section'))
    reset = button('全部初始化（开发测试）', lambda: execute(
        lambda: __import__('application_reset_ui').request_reset(host)))
    reset.setObjectName('fulfillmentRiskAction')
    layout.addWidget(reset)
    layout.addWidget(button('关闭', dialog.reject))
    dialog.exec()
