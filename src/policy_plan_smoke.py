"""Qt checks reached only from the isolated policy fixture."""
import json
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox, QFileDialog, QLineEdit
from openpyxl import load_workbook

import special_plans as sp
from daily_plan_editor import DailyPlanEditor


def edit(table,i,j,value):
    index=table.model().index(i,j)
    table.setCurrentIndex(index)
    table.scrollTo(index)
    table.setFocus()
    QTest.keyClick(table,Qt.Key.Key_F2)
    editor=table.indexWidget(index)
    if isinstance(editor,QComboBox):
        editor.setCurrentText(str(value))
    elif isinstance(editor,QLineEdit):
        editor.selectAll()
        QTest.keyClicks(editor,str(value))
    else:
        raise AssertionError('单元格没有打开编辑器')
    QTest.keyClick(editor,Qt.Key.Key_Return)
    QApplication.processEvents()
    assert index.data()==str(value),index.data()


def product(d,sku,goal,n):
    picker=d.product_picker
    i=picker.page_keys().index(sku)
    edit(picker.table,i,3,goal)
    edit(picker.table,i,4,n)
    assert sku in picker.checked


def exercise(desk,catalog,modal,evidence,click,shot,check,button):
    previous=modal['handler']
    desk.actor.setText('隔离验收')
    products=['SAME','DAY45','SOLD','DAY46']

    def handle(d):
        if not isinstance(d,DailyPlanEditor):return previous(d)
        if d.property('testingPlan'):return False
        d.setProperty('testingPlan',True)
        if not d.original:
            d.name.setText('两店四款')
            f=evidence/'空白模板'/'商品与每店默认数量.xlsx'
            with patch.object(QFileDialog,'getSaveFileName',return_value=(str(f),'')):
                click(button(d,'下载商品模板'))
            b=load_workbook(f)
            for sku in products:b.active.append([sku,None,'新增数量',99])
            filled=evidence/'商品填量.xlsx'
            b.save(filled);b.close()
            with patch.object(QFileDialog,'getOpenFileName',return_value=(str(filled),'')):
                click(button(d,'导入商品'))
            check(len(d.product_picker.checked)==4,'商品模板填量并选择四款')
            shot(d,'01选品填量')
            click(d.forward)
            d.store_picker.select(['NS01','NS03'])
            shot(d,'02选门店')
            click(d.forward)
            check(len(d.grid.model().rows)==8 and all(r[4]=='99' for r in d.grid.model().rows),'2店4款每店99')
            edit(d.grid,0,4,11)
            click(d.back);click(d.back)
            product(d,'SAME','新增数量',10)
            click(d.forward);click(d.forward)
            check(d.grid.model().rows[0][4]=='11' and d.grid.model().rows[4][4]=='10',
                  '修改商品默认量只影响未单改的门店')
            edit(d.grid,0,4,99)
            click(d.back);click(d.back)
            product(d,'SAME','新增数量',99)
            click(d.forward);click(d.forward)
            shot(d,'03逐店计划')
            click(d.forward)
            check(d.pages.currentIndex()==3 and len(d.draft['lines'])==8,'792件进入核对，没有总配额拦截')
            check(all(r['store_name'] and r['name'] for r in d.draft['lines']),'发布前门店与商品均有名称')
            shot(d,'04核对发布')
            d.tabs.setCurrentIndex(1)
            check(all(r[2:]==['2','198'] for r in d.totals.model().rows),'每款新增合计198')
            shot(d,'05按商品合计')
        else:
            d.reason.setText('单店更正')
            click(d.forward);click(d.forward)
            edit(d.grid,0,3,'持有下限')
            edit(d.grid,0,4,6)
            d.grid.selectRow(1);click(button(d,'取消高亮行'))
            click(d.back);click(d.forward)
            check(d.grid.model().rows[0][3:5]==['持有下限','6'] and not d.grid.model().rows[1][0],
                  '返回后保留修改和取消勾选')
            click(d.forward)
            check(len(d.totals.model().rows)==5,'持有和新增单独合计')
            shot(d,'06修订核对')
        click(d.forward)
        check(bool(d.value),'确认发布 '+d.error.text())
        return True

    modal['handler']=handle
    click(button(desk,'新建政策订单'))
    if modal['error']:raise RuntimeError(modal['error'])
    with sp.connection(desk.path) as db:
        first=sp.read(db,desk.key())
    check(sum(int(r['target']) for r in first['lines'])==792 and 'observation_time' not in first,
          '已发布792件，无定时核对设置')
    desk.edit(True)
    if modal['error']:raise RuntimeError(modal['error'])
    with sp.connection(desk.path) as db:
        revised=sp.read(db,desk.key())
        check(sp.read(db,desk.key(),1)==first and revised['version']==2,'原版保留，修订生成V2')
        check(not db.execute('SELECT count(*) FROM special_runs').fetchone()[0],'发布和修订均未分仓占库')
    values={(r['store'],r['sku']):(r['goal_type'],r['target']) for r in revised['lines']}
    check(values['NS01','SAME']==('持有下限','6') and values['NS03','SAME']==('新增数量','99')
          and values['NS01','DAY45'][1]=='0','取消原行保留零量，同款不同店类型独立')
    (evidence/'逐店计划版本.json').write_text(json.dumps([first,revised],ensure_ascii=False,indent=2),'utf8')
