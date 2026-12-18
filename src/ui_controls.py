"""Shared styling and file selection controls; no application import."""
from pathlib import Path
from PySide6.QtCore import Qt,Signal,QSize
from PySide6.QtWidgets import QFrame,QVBoxLayout,QHBoxLayout,QLabel,QPushButton,QFileDialog,QListWidget,QAbstractItemView,QStyle

STYLE='''
QWidget {font-family:"Microsoft YaHei UI";font-size:10pt;color:#22383C;}
QMainWindow,QDialog {background:#F3F6F7;}
QFrame#card {background:white;border:1px solid #DEE6E8;border-radius:10px;}
QLabel#title {font-size:23pt;font-weight:600;color:#153C43;}
QLabel#section {font-size:15pt;font-weight:600;}
QLabel#muted {color:#647A80;}
QLabel#metric {font-size:20pt;font-weight:600;color:#12665C;}
QPushButton {background:white;border:1px solid #CCDADD;border-radius:6px;padding:8px 16px;}
QPushButton:hover {background:#EAF3F3;border-color:#78AAA4;}
QPushButton:disabled {background:#EDF1F2;color:#9CAEB2;border-color:#E2E8EA;}
QPushButton#primary {background:#176C63;color:white;border:none;font-weight:600;}
QPushButton#primary:hover {background:#12574F;}
QPushButton#primary:disabled {background:#A3C0BC;color:#F8FCFB;}
QPushButton#auxiliary {background:transparent;border:1px solid transparent;padding:5px 9px;}
QPushButton#auxiliary:hover {background:#E3EEEE;border-color:#B6CFCE;}
QPushButton#auxiliary:disabled {color:#9CAEB2;}
QLineEdit,QComboBox,QDoubleSpinBox {background:white;border:1px solid #CBDADD;border-radius:5px;padding:6px;min-height:20px;}
QCheckBox {spacing:8px;} QCheckBox::indicator {width:18px;height:18px;}
QTableView,QTableWidget {background:white;alternate-background-color:#F7FAFA;border:1px solid #DFE7E9;gridline-color:#EDF1F2;selection-background-color:#DDEFEA;selection-color:#153C43;}
QHeaderView::section {background:#EAF1F2;border:none;border-bottom:1px solid #D5E2E4;padding:9px;font-weight:600;}
QTextBrowser {background:white;border:1px solid #DFE7E9;border-radius:8px;padding:10px;}
QProgressBar {border:none;background:#DDE8E8;border-radius:4px;height:6px;}
QProgressBar::chunk {background:#258978;border-radius:4px;}
QFrame#supplyPlanNavigation {background:#E8F0F0;border-right:1px solid #D4E3E3;}
QScrollArea#consoleNavigationScroll, QScrollArea#consoleNavigationScroll QWidget {background:#E8F0F0;}
QToolButton#consoleNavigationGroup {border:none;padding:4px 2px;color:#536B70;font-weight:600;}
QToolButton#consoleCollapse {background:#F8FBFB;border:1px solid #C9DAD9;border-radius:5px;padding:5px;}
QPushButton#consoleNavigationItem {text-align:left;color:#193F40;background:transparent;border:1px solid transparent;padding:4px 10px;}
QPushButton#consoleNavigationItem:hover, QPushButton#consoleNavigationItem:focus {background:#F4F9F8;border-color:#8FB5AE;}
QPushButton#consoleNavigationItem[current="true"] {background:#CDE5E0;border-color:#A7CAC1;color:#12655C;font-weight:600;}
QWidget#supplyPlanContents {background:#F3F6F7;}
QTabWidget#fulfillmentTabs::pane {border:0;}
QTabWidget#fulfillmentTabs::tab-bar {alignment:right;}
QTabBar#fulfillmentContextTabs::tab {background:transparent;border:0;border-bottom:2px solid transparent;border-radius:4px;padding:6px 10px;color:#526C71;}
QTabBar#fulfillmentContextTabs::tab:hover {background:#E9F2F0;}
QTabBar#fulfillmentContextTabs::tab:selected {background:#E4F0ED;color:#125F56;font-weight:600;border-bottom-color:#4F998D;}
QLabel#fulfillmentHeading {font-size:17pt;font-weight:650;color:#153C43;padding:2px 2px;}
QWidget#fulfillmentDesk QPushButton {padding:4px 8px;}
QWidget#fulfillmentDesk QPushButton#primary {padding:6px 12px;}
QWidget#fulfillmentDesk QPushButton#fulfillmentStep {padding:4px 7px;min-height:21px;background:#F5F8F8;border-color:#E2E9EB;}
QWidget#fulfillmentDesk QPushButton#fulfillmentStep:hover {background:#EDF5F3;border-color:#A5C9C3;}
QWidget#fulfillmentDesk QPushButton#fulfillmentStep[current="true"] {background:#DCEDE9;border-color:#83BCB1;color:#12534C;font-weight:600;}
QWidget#fulfillmentQuery QLineEdit,QWidget#fulfillmentQuery QComboBox {padding:4px 6px;min-height:17px;}
QToolButton#fulfillmentMenu {background:#FFFFFF;border:1px solid #D6E3E4;border-radius:5px;padding:4px 6px;}
QToolButton#fulfillmentMenu:hover {background:#E5F1EF;border-color:#92BDB7;}
QFrame#fulfillmentMetrics {background:#FFF;border:1px solid #DEE8E8;border-radius:7px;}
QFrame#fulfillmentMetric {border-right:1px solid #EBF1F1;}
QLabel#fulfillmentCaption {font-size:9pt;color:#536D73;}
QLabel#fulfillmentNumber {font-size:15pt;font-weight:650;color:#174C48;}
QLabel#fulfillmentNumber[warning="true"] {color:#875811;}
QWidget#fulfillmentFooter {background:#EAF2F1;border:1px solid #D8E6E4;border-radius:6px;}
QWidget#fulfillmentDesk QHeaderView::section,QWidget#fulfillmentMaintenance QHeaderView::section {padding:5px 4px;background:#EDF3F3;}
QTreeView#fulfillmentOrders::item {min-height:30px;}
QTreeView#fulfillmentOrders[rowDensity="compact"]::item {min-height:27px;}
QTreeView#fulfillmentOrders[rowDensity="roomy"]::item {min-height:35px;}
QListWidget#fulfillmentGroups {background:#FFFFFF;border:0;outline:0;}
QListWidget#fulfillmentGroups::item {padding:5px 6px;border-radius:4px;}
QListWidget#fulfillmentGroups::item:selected {background:#DDEDE9;color:#16564F;}
QWidget#fulfillmentDetails {background:#FFFFFF;}
QLabel#fulfillmentOrderStatus {color:#16655D;font-weight:650;}
QTabWidget#fulfillmentDetailsTabs::pane {border:0;border-top:1px solid #DFE9E9;}
QTabBar#fulfillmentDetailTabsBar::tab {background:transparent;border:0;border-bottom:2px solid transparent;border-radius:4px;padding:5px 4px;color:#526C71;font-size:9pt;}
QTabBar#fulfillmentDetailTabsBar::tab:hover {background:#E9F2F0;}
QTabBar#fulfillmentDetailTabsBar::tab:selected {background:#E4F0ED;color:#125F56;font-weight:600;border-bottom-color:#4F998D;}
QWidget#fulfillmentDesk QPushButton#fulfillmentSmallAction {padding:2px 5px;color:#176C63;}
QWidget#fulfillmentDesk QPushButton#fulfillmentChip {padding:2px 7px;color:#426963;background:#EAF3F1;border-color:#CBDDD9;}
QFrame#fulfillmentDanger {background:#FBF4F2;border:1px solid #ECDCD7;border-radius:6px;}
QLabel#fulfillmentRiskTitle {color:#9A4032;font-weight:650;}
QPushButton#fulfillmentRiskAction:enabled {color:#9A4032;border-color:#DFBFB6;}
QListWidget#dailyGroups::item {padding:4px 6px;}
QFrame#dailyFooter {background:#E7EFEE;border:1px solid #D2E1E0;border-radius:6px;}
QLabel#dailyNumber {font-size:17pt;font-weight:650;color:#174C48;}
QPushButton#dailyStep {text-align:center;padding:4px 6px;min-height:27px;}
QPushButton#dailyStep[current="true"] {background:#DDEDE9;border-color:#619C94;color:#12534C;font-weight:650;}
QToolButton#dailyMenu {background:#FFFFFF;border:1px solid #C9DCDE;border-radius:5px;padding:4px 8px;}
QToolButton#dailyMenu:hover,QToolButton#dailyMenu:checked {background:#E2F0EE;border-color:#8CB8B2;}
QToolButton#dailyMenu:disabled {color:#849799;}
QFrame#consolePanel {background:#FFFFFF;border:1px solid #D9E5E6;border-radius:8px;}
QFrame#consoleJobDivider {background:#E4EDED;}
QLabel#consoleTitle {font-size:21pt;font-weight:600;color:#153C43;}
QLabel#consoleHeading {font-size:13pt;font-weight:600;color:#153C43;}
QTabWidget#configurationParameterTabs::pane {border:0;border-top:1px solid #D5E2E4;}
QTabBar#configurationParameterTabBar::tab {background:transparent;color:#526C71;border:0;border-bottom:2px solid transparent;padding:5px 8px;}
QTabBar#configurationParameterTabBar::tab:selected {background:#E4F0ED;color:#125F56;border-bottom-color:#4F998D;font-weight:600;}
QDialog#configurationParameterEditor QDoubleSpinBox {padding:2px 5px;min-height:16px;margin:1px;}
QLabel#consoleCardCaption, QLabel#consoleRowTitle {font-size:10pt;font-weight:600;color:#23484A;}
QLabel#consoleNumber {font-size:17pt;font-weight:600;color:#176C63;}
QLabel#consoleNumber[unknown="true"] {font-size:13pt;color:#526D73;}
QLabel#consoleNote {font-size:9pt;color:#536D73;}
QPushButton#dailyPrepareAction {padding:3px 7px;}
QPushButton#dailyPrepareAction[accent="true"]:enabled {background:#176C63;color:white;border-color:#176C63;font-weight:600;}
QPushButton#dailyPrepareAction[accent="true"]:hover {background:#12574F;}
QFrame#dailyPrepareControls {background:#FFFFFF;border:1px solid #D9E5E6;border-radius:8px;}
QFrame#dailyPrepareControls QComboBox {padding:3px 5px;min-height:19px;}
QFrame#dailyPrepareControls QToolButton#dailyMenu {padding:2px 5px;}
QLabel#dailyPrepareStatus[tone="ready"] {color:#176C63;}
QLabel#dailyPrepareStatus[tone="review"] {color:#875811;}
QPushButton#consoleTaskCard {background:#EDF6F4;border-color:#D6E7E3;padding:0;}
QPushButton#consoleTaskCard[attention="true"]:enabled {background:#FCF5E6;border-color:#E6D3AD;}
QPushButton#consoleTaskCard:hover, QPushButton#consoleTaskCard:focus {background:#DDEFEA;border-color:#7AAD9F;}
QPushButton#consoleTaskCard:disabled {background:#F3F6F6;border-color:#E2EAEA;}
QPushButton#businessDecisionFilter {background:#FFFFFF;border-color:#D6E7E3;padding:4px 8px;}
QPushButton#businessDecisionFilter:checked {background:#D9EBE6;border-color:#7AAD9F;color:#125850;font-weight:600;}
QPushButton#businessDecisionFilter:hover {border-color:#7AAD9F;}
QToolButton#consoleStatusLink {background:transparent;border:1px solid transparent;border-radius:4px;padding:3px 4px;font-size:9pt;color:#3B585D;}
QToolButton#consoleStatusLink:hover, QToolButton#consoleStatusLink:focus {background:#E5F1EE;border-color:#ACCCC3;}
QPushButton#consoleRowButton {padding:3px 7px;font-size:9pt;color:#176C63;}
'''

def label(text,name=None):
    x=QLabel(text)
    if name:x.setObjectName(name)
    x.setWordWrap(True);return x


def button(text,fn,primary=False):
    x=QPushButton(text);x.setAutoDefault(False);x.clicked.connect(fn)
    action=auxiliary_action(text)
    if action:
        x.setObjectName('auxiliary');x.setProperty('auxiliaryAction',action)
        icon={'previous':QStyle.StandardPixmap.SP_ArrowBack,'next':QStyle.StandardPixmap.SP_ArrowForward,
              'retry':QStyle.StandardPixmap.SP_DialogResetButton,'refresh':QStyle.StandardPixmap.SP_BrowserReload,
              'close':QStyle.StandardPixmap.SP_TitleBarCloseButton,'stop':QStyle.StandardPixmap.SP_MediaStop}[action]
        x.setIcon(x.style().standardIcon(icon));x.setIconSize(QSize(18,18));x.setMinimumSize(36,34)
        x.setAccessibleName(text);x.setToolTip(text);x.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        if text in ('上一页','下一页','关闭'):x.setText('')
    elif primary:x.setObjectName('primary')
    return x


def auxiliary_action(text):
    """Only control verbs, never infer deletion or business confirmation actions."""
    for action,prefixes in [('previous',('上一页','上一步','返回','← 返回')),('next',('下一页','下一步')),
            ('retry',('重试','重跑','核对原任务并继续')),('refresh',('刷新','重新检查后台')),('close',('关闭',)),('stop',('停止',))]:
        if text.startswith(prefixes):return action
    return None


class FileCard(QFrame):
    changed=Signal(str)
    def __init__(self,title,description):
        super().__init__();self.path='';self.setObjectName('card');self.setAcceptDrops(True)
        v=QVBoxLayout(self);v.setContentsMargins(20,20,20,20);v.setSpacing(12)
        v.addWidget(label(title,'section'));v.addWidget(label(description,'muted'))
        self.filename=label('拖入 .xlsx 文件，或点击下方选择','muted');self.filename.setMinimumHeight(46);v.addWidget(self.filename)
        self.pick=button('选择 Excel 文件',self.choose);v.addWidget(self.pick,0,Qt.AlignmentFlag.AlignLeft)
        from import_ui import download
        v.addWidget(button('下载商品资料模板' if '资料' in title else '下载补货模板',lambda:download(self,'legacy' if '资料' in title else 'sales')))
    def choose(self):
        p,_=QFileDialog.getOpenFileName(self,'选择Excel文件',str(Path(self.path).parent) if self.path else '', 'Excel 工作簿 (*.xlsx)')
        if p:self.set_path(p)
    def set_path(self,p):
        self.path=str(Path(p));self.filename.setText(Path(p).name);self.filename.setToolTip(self.path);self.pick.setText('更换文件');self.changed.emit(self.path)
    def dragEnterEvent(self,event):
        if event.mimeData().hasUrls() and len(event.mimeData().urls())==1 and event.mimeData().urls()[0].toLocalFile().lower().endswith('.xlsx'):event.acceptProposedAction()
    def dropEvent(self,event):self.set_path(event.mimeData().urls()[0].toLocalFile());event.acceptProposedAction()


class SalesFiles(QFrame):
    changed=Signal()
    def __init__(self):
        super().__init__();self.paths=[];self.setAcceptDrops(True);self.setObjectName('card')
        v=QVBoxLayout(self);v.addWidget(label('补货建议 · 支持多文件、多门店','section'))
        v.addWidget(label('将一个或多个 .xlsx 拖到这里；自动按门店编码归集，不叠加重复库存。移出列表不会删除磁盘原文件。','muted'))
        self.list=QListWidget();self.list.setMinimumHeight(120);self.list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection);v.addWidget(self.list)
        row=QHBoxLayout();row.addWidget(button('添加补货文件',self.choose));
        from import_ui import download
        row.addWidget(button('下载补货模板',lambda:download(self,'sales')));row.addWidget(button('移出本次文件列表',self.remove));row.addStretch();v.addLayout(row)
    def choose(self, *, host=None):
        from work_feedback_ui import choose_workbooks
        files=choose_workbooks(self,'添加补货建议','Excel (*.xlsx)',host=host)
        if files:self.add_paths(files)
    def add_paths(self,files):
        self.added = []
        for p in files:
            path=str(Path(p).resolve())
            if path.lower().endswith('.xlsx'):
                self.added.append(path)
                if path not in self.paths:self.paths.append(path)
        self.refresh();self.changed.emit()
        self.added = []
    def refresh(self):
        self.list.clear()
        for p in self.paths:self.list.addItem(Path(p).name);self.list.item(self.list.count()-1).setToolTip(p)
    def remove(self):
        for i in sorted([self.list.row(x) for x in self.list.selectedItems()],reverse=True):self.paths.pop(i)
        self.refresh();self.changed.emit()
    def dragEnterEvent(self,event):
        if event.mimeData().hasUrls() and all(u.toLocalFile().lower().endswith('.xlsx') for u in event.mimeData().urls()):event.acceptProposedAction()
    def dropEvent(self,event):self.add_paths([u.toLocalFile() for u in event.mimeData().urls()]);event.acceptProposedAction()


