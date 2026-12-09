"""Small, explicit navigation help; no automatic imports or business edits."""
from PySide6.QtGui import QShortcut,QKeySequence
from PySide6.QtWidgets import QDialog,QVBoxLayout,QTextBrowser
from ui_controls import button

GUIDE='''第一次做补货
1. 日常补货 → 准备数据：拖入门店补货建议（可以多个文件、一份多店）。导入框可下载最低标准模板，编码请保留为文本。
2. 分别导入河北仓、山东仓商品资料，外部指定仓库。单仓只需导入该仓。旧版混合资料可使用兼容入口。资料维护后可多次复用。
3. 点击检查文件。先核对失败文件、字段和重复冲突；冲突可筛选后按来源批量提出选择，默认不替你决定。
4. 选择门店，确认主从仓、预算、参数。不限预算可先计算；启用预算必须先导入必卖清单。无分类沿用快销，销量库存和补货量均为库存单位。
5. 点击开始计算。空位会继续下一店；停止只停止后续任务，正在运行的门店安全完成。参数变动后需重算。
6. 在「准备数据」为两仓分别选择新品来源。静态使用同一份运营确认清单，动态按实际供货仓的首入库日识别 0 至 45 天新品。开始计算时冻结清单，续作沿用。核对结果时查看新品推荐和待核项。
7. 决策复查按日期、门店和商品查询。先打开单据，再点选商品查看当时参数、销量库存、商品资料。表单导出用于追溯，不是签发单；回传数量独立保存，不覆盖签发建议。

快捷键：Ctrl+1 首页总览；Ctrl+2 日常补货；Ctrl+3 订单跟踪；Ctrl+4 决策复查；Ctrl+5 参数设置；Ctrl+S 保存草稿；Ctrl+Enter 开始计算；F1 本帮助。保存和计算只在对应按钮可用时触发，原有确认仍保留。
'''

def install(win):
    def guide():
        d=QDialog(win);d.setWindowTitle('首次使用 / 快捷键');d.resize(850,650);v=QVBoxLayout(d);text=QTextBrowser();text.setPlainText(GUIDE);v.addWidget(text);v.addWidget(button('进入准备数据',lambda:(d.accept(),win.show_section(1),win.navigate(0))));v.addWidget(button('关闭',d.accept));d.exec()
    actions=[('Ctrl+1',lambda:win.show_section(0)),('Ctrl+2',lambda:win.show_section(1)),('Ctrl+3',lambda:__import__('business_scenes').open_tracking(win)),('Ctrl+4',lambda:win.show_section(2)),('Ctrl+5',lambda:__import__('configuration_home').open_view(win,'parameters')),('Ctrl+S',win.save_job_btn.click),('Ctrl+Return',win.calculate_btn.click),('F1',guide)]
    win._navigation_shortcuts=[]
    for key,action in actions:
        shortcut=QShortcut(QKeySequence(key),win);shortcut.activated.connect(action);win._navigation_shortcuts.append(shortcut)
