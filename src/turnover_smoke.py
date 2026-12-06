"""Windows workbench acceptance on the isolated NS three-store fixture."""
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton


def exercise(win, modal, report, click, wait, drop, shot, check, button, calculate):
    from history_ui import ArchiveDialog
    cache = report['phase'] == 'turnover-cache'

    def select(table, index):
        table.scrollTo(index)
        QApplication.processEvents()
        QTest.mouseClick(table.viewport(), Qt.MouseButton.LeftButton,
                         pos=table.visualRect(index).center())

    def handle(dialog):
        if dialog.windowTitle().startswith('作业记录'):
            shot(dialog, '当日缓存入口')
            click(button(dialog, '用当日缓存重新计算'))
            return True
        if not isinstance(dialog, ArchiveDialog):
            return False
        audit = dialog.children_views.get(2)
        if audit is None or not audit.loaded_key:
            return False
        if audit.scope.currentText() != '商品完整计算依据':
            audit.scope.setCurrentText('商品完整计算依据')
            return False
        if audit.loaded_key[1] != 'T01':
            idx = next(i for i,r in enumerate(audit.product_model.rows) if r[0]=='T01')
            select(audit.products, audit.product_model.index(audit.product_model.indices.index(idx),0))
            return False
        saved = report['historical'] = audit.model.rows[:3]
        check([float(r[1]) for r in saved[:2]]==[12,12] and saved[2][1]=='通过'
              and '100%' not in str(saved), '历史签发保留旧资格')
        shot(dialog,'历史签发')
        dialog.reject()
        return True

    modal['handler'] = handle
    click(win.top_nav[1])
    click(win.nav[0])
    if cache:
        click(win.history_btn)
    else:
        drop(win.sales, '三店补货建议.xlsx')
    wait(lambda: win.loaded and win.worker is None, '准备补货数据')
    raw = next(d for d,m in win.loaded['normalized'] if d['B']=='NS01' and d['E']=='T01')
    report['input_days'] = raw['P']
    check(raw['P']==(12 if cache else 14), '核实计算前的周转字段')
    calculate()
    expected = [(14,0),(12,1),(15,1),(6,1),(28,0),('待复核',0),(13,0),(0,1),
                (12,0),(14,0),(1,1),(15,0),(14,0),('无动销',0),(20,0)]
    cases = {'NS01':{'T%02d'%n:(days,11 if n==9 else 12,bi)
                      for n,(days,bi) in enumerate(expected,1)},
             'NS02':{'T01':(14,15,1),'T09':(12,12,1)}}
    for store, tests in cases.items():
        click(win.nav[3])
        select(win.overview, win.overview.model().index(win.overview_codes.index(store),0))
        win.mode.setCurrentText('全部商品')
        rows = report['calculations'][store] = {}
        for sku, wanted in tests.items():
            idx = next(i for i,d in enumerate(win.model.rows) if d['E']==sku)
            row = win.model.rows[idx]
            actual = tuple(row[k] for k in ('P','AI','BI'))
            check(actual==wanted, f'{store} {sku} 天数、阈值和资格 {actual}')
            select(win.table, win.proxy.mapFromSource(win.model.index(idx,1)))
            shown = win.details.toPlainText()
            check(all(t in shown for t in (sku,'资格周转天数','生效周转阈值','在途计入100%',row['_qualification_reason'])),
                  store+' '+sku+' 商品计算依据')
            keys = 'E AU U K L I J V P AI AJ BI AS _audit _qualification_reason'.split()
            rows[sku] = dict(expected=wanted, result={k:row[k] for k in keys}, shown=shown)
            split = win.detail_panel.parentWidget()
            split.setSizes([split.width()//2, split.width()//2])
            QApplication.processEvents()
            caption = win.details.document().find('常规资格判定')
            bar = win.details.verticalScrollBar()
            bar.setValue(bar.value()+win.details.cursorRect(caption).top()-8)
            shot(win.detail_panel, store+'-'+sku)
    items = report['calculations']['NS01']
    check(items['T03']['result']['_qualification_reason']=='低月销低售价放行','低售价独立放行')
    check(items['T06']['result']['AS']=='输入待核','空白在途数量留待核')
    check(not items['T10']['result']['_audit']['applied'] and items['T11']['result']['_audit']['applied'],
          '一箱例外拦截与放行对照')
    if cache:
        click(win.top_nav[2])
        wait(lambda:bool(win.archive_orders),'查看原签发')
        i = next(i for i,o in enumerate(win.archive_orders) if o['store']=='NS01')
        cells = (win.archive_table.cellWidget(i,c) for c in range(win.archive_table.columnCount()))
        click(next(b for b in cells if isinstance(b,QPushButton) and b.text()=='查看单据'))
        check('historical' in report, '读取 r53 签发快照')
