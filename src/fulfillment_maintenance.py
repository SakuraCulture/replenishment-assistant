"""Order maintenance with the original cleanup and migration contracts."""
from PySide6.QtWidgets import QDialog, QFrame, QVBoxLayout

from business_ui import grid
from daily_desk import row
from data_maintenance_ui import remove
from order_migration_ui import open_migration
from ui_controls import button, label


def show(page):
    heads = tuple(page.checked.values())
    dialog = QDialog(page)
    dialog.setWindowTitle('订单维护')
    dialog.setObjectName('fulfillmentMaintenance')
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(15, 13, 15, 13)
    layout.setSpacing(9)
    layout.addWidget(label('订单维护', 'consoleHeading'))
    stores = len({h['store'] for h in heads})
    warehouse = '、'.join(sorted({h['warehouse'] for h in heads}))
    dates = sorted({h['day'] for h in heads})
    synopsis = f'已勾选 {len(heads)} 张仓单 · {stores} 家门店'
    if dates:
        synopsis += ' · ' + warehouse + ' · ' + (dates[0] + ' 至 ' + dates[-1] if len(dates) > 1 else dates[0])
    layout.addWidget(label(synopsis, 'consoleNote'))
    if heads:
        table, _ = grid(dialog, ['门店', '仓', '业务日期', '补货单号', '当前进度'],
                        [[h[k] for k in ('name', 'warehouse', 'day', 'number', 'status')] for h in heads])
        table.setObjectName('fulfillmentOrders')
        for col, width in enumerate((150, 62, 95, 250, 110)):
            table.setColumnWidth(col, width)
        table.verticalHeader().setDefaultSectionSize(28)
        height = min(185, 44 + 28*len(heads))
        table.setMinimumHeight(height)
        table.setMaximumHeight(height)
        layout.addWidget(table)

    layout.addWidget(label('任务恢复', 'consoleRowTitle'))
    layout.addLayout(row(button('批次作业日志', page.logs), button('恢复并继续原操作', page.recover_operation), None))
    layout.addWidget(label('全部本地资料', 'consoleRowTitle'))
    layout.addLayout(row(button('完整订单迁移／导入与参数导出', lambda: open_migration(dialog, page.host)), None))

    danger = QFrame(dialog)
    danger.setObjectName('fulfillmentDanger')
    group = QVBoxLayout(danger)
    group.setContentsMargins(10, 8, 10, 8)
    group.addWidget(label('永久删除', 'fulfillmentRiskTitle'))
    group.addWidget(label('永久删除针对所选本地仓单。预检将列出涉及的任务和关联资料。',
                          'consoleNote') if heads else label('请先在订单清单勾选需要预检的仓单。', 'consoleNote'))
    delete = button('进入永久删除预检', lambda: remove(dialog, page.host, heads))
    delete.setObjectName('fulfillmentRiskAction')
    delete.setEnabled(bool(heads))
    group.addLayout(row(delete, None))
    layout.addWidget(danger)
    close = button('关闭', dialog.reject)
    close.setText('关闭')
    close.setAutoDefault(False)
    layout.addLayout(row(None, close))
    dialog.resize(760, dialog.sizeHint().height())
    dialog.exec()
    dialog.deleteLater()
