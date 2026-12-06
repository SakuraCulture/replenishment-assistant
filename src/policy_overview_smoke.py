"""Qt checks on an explicitly marked local policy fixture. No platform actions."""
import json
from unittest.mock import patch
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from special_ui import Desk
import policy_overview as overview
import policy_progress as pp
import policy_round


def exercise(win,evidence,click,shot,check,button,write):
    ref=json.loads((evidence.parent/'expected.json').read_text('utf8'))
    with patch.object(pp,'stages',wraps=pp.stages) as stages:
        desk=Desk(win,'policy')
        check(stages.call_count==ref['orders'],'共享仓单逐张读取一次')
    desk.show()
    QApplication.processEvents()
    t=desk.policy_list
    def read():
        return {t.item(i,0).text():[t.item(i,j).text() for j in range(1,8)]
                for i in range(t.rowCount())}
    check(desk.tabs.currentWidget()==desk.policy_list_page,'默认打开政策进度首页')
    check(read()==ref['rows'],'首页逐政策核对 '+str(read()))
    if ref.get('recheck'):
        with patch.object(pp.purchase,'bindings',return_value={}):
            click(button(desk,'刷新工作台'))
            check(read()[ref['title']][1]=='0/4','关联依据未返回时撤去完成状态')
        click(button(desk,'刷新工作台'))
        check(read()==ref['rows'],'同窗口刷新恢复实际关联状态')
    shot(desk,'首页')
    write('首页.json',dict(rows=read(),totals=desk.policy_totals.text()))
    for label,titles in ref['filters'].items():
        desk.policy_filter.setCurrentText(label)
        check(set(read())==set(titles),'筛选 '+label)
    desk.policy_filter.setCurrentText(overview.FILTERS[0])
    desk.policy_group.setCurrentIndex(1)
    check(t.columnCount()==7 and t.rowCount()==2,'按门店回看两家店')
    desk.policy_group.setCurrentIndex(0)
    desk.policy_search.setText(ref['search'])
    check(ref['title'] in read(),'中文门店名称可搜索')
    desk.policy_search.clear()
    i=list(read()).index(ref['title'])
    cell=t.item(i,1)
    t.scrollToItem(cell)
    pos=t.visualItemRect(cell).center()
    QTest.mouseClick(t.viewport(),Qt.MouseButton.LeftButton,pos=pos)
    QTest.mouseDClick(t.viewport(),Qt.MouseButton.LeftButton,pos=pos)
    check(desk.tabs.currentIndex()==0 and desk.plans.currentText()==ref['title'],'双击打开本政策目标与差额')
    shot(desk,'目标与差额')
    actual=[{key:desk.rows.item(i,j).text() for j,(key,_) in enumerate(policy_round.FIELDS)}
            for i in range(desk.rows.rowCount())]
    check(ref['rows'][ref['title']][1] in desk.round_note.text(),'首页与明细的仓单进度一致')
    check({x['store']+'/'+x['sku']:x['gap'] for x in actual}==ref['gaps'],'核对两店六条目标差额')
    write('逐款明细.json',actual)
    desk.reject()
