"""Operator-path regression with isolated services and frozen business records."""
from contextlib import ExitStack
from unittest.mock import patch
from PySide6.QtWidgets import QFileDialog
from joined_filters_smoke import click, find, apply, pause, dump
from joined_fields import column_key
from daily_continuity_smoke import Walk
from joined_filters_cases import select_cell


def journey(run):
    run.report.update(entry=('定时接手' if run.mode=='scheduled' else '日常补货')+
                      ' → 签发 → 门店回传 → 运营签发 → 库存分配 → 聚水潭 → 实付 → 翱象 → 实收',
                      injection='文件选择、门店回传和平台均为合成样本。仅模拟经办人。筛选动作和授权动作分别计数。',
                      sample='QA87001 双仓，回传40+40，河北有17，山东有12，单价2元，实配金额58元')
    touched=set()
    class WalkWithQueries(Walk):
        def shot(self,widget,name):
            super().shot(widget,name)
            run.log('业务环节 '+name)
            if name in touched or widget is self.win:return
            touched.add(name)
            if name in ('门店回传','运营确认','实付核对'):
                review=widget.review if name=='门店回传' else widget
                bar=review.joined_goods.active
                self.pump(110)
                run.check(name+' 初始范围',2,review.model.rowCount())
                apply(bar,column_key('商品编码'),'in','0001')
                run.check(name+' 仅看河北，完整保存两份',[1,2],[review.model.rowCount(),review.review_count])
                if name=='实付核对':
                    run.check('付款不随查货缩小',[True,False,False],['58.00' in review.payment_total.text(),
                                                review.complete.isChecked(),review.save.isEnabled()])
                run.shot('筛选-'+name,widget)
            if name=='库存分配':
                view=widget.review
                before=repr(widget.plan['payload']['plans'])
                select_cell(view.store_table,view.store_model.index(0,0))
                self.pump(150)
                run.check('P13 原分配两仓',2,view.model.rowCount())
                apply(view.joined_detail.active,'line6','gt','25')
                run.check('P13 仅剩山东减量28',[1,'山东仓'],[view.model.rowCount(),view.model.rows[view.model.indices[0]][0]])
                run.check('P13 明细按实际可见计数，分配保持整批',True,
                          '当前查看 1 / 2 行' in view.detail_note.text() and '筛选不改变分配和导出范围' in view.detail_note.text())
                run.check('P13 分配内容与优先顺序完整',True,before==repr(widget.plan['payload']['plans']))
                run.shot('筛选-库存分配',widget)
                click(find(widget,'← 返回门店汇总',text=True))
            if name in ('聚水潭授权','翱象授权'):
                jst=name=='聚水潭授权'
                selected=widget.selected if jst else widget.checked_uploads
                bar=widget.joined
                def effects():return sum(c[0]=='order.import' for c in self.jst.calls),len(self.ax.state['uploads'])
                start=effects()
                apply(bar,column_key('仓'),'in','河北仓')
                run.check(name+' 仅一张可办',1,len(selected()))
                run.shot('筛选-'+name,widget)
                click(bar.clear_button)
                run.check(name+' 还原已勾两张',2,len(selected()))
                run.check(name+' 筛选新增提交',(0,0),tuple(a-b for a,b in zip(effects(),start)))
                run.shot('恢复-'+name,widget)
    walk=run.win._daily_qa=WalkWithQueries(run.app,run.win,run.root,'exercise')
    try:
        walk.begin()
        with ExitStack() as stack:
            stack.enter_context(patch.object(QFileDialog,'getOpenFileNames',lambda *a,**k:(walk.selection,'Excel (*.xlsx)')))
            stack.enter_context(patch.object(QFileDialog,'getExistingDirectory',lambda *a,**k:str(walk.export)))
            stack.enter_context(patch('export_locations.initial_directory',lambda *a,**k:str(walk.export)))
            walk.walk(stack)
        run.check('整批正常结束，均保留原单', [2,2,2,2], [walk.stage_count('payment'),walk.stage_count('receipt'),
                                              len(walk.jst.orders),len(walk.ax.state['uploads'])])
        run.check('业务决定节点',7,sum(c['business'] for c in walk.ledger))
        run.check('所测环节齐全',[],sorted({'门店回传','运营确认','实付核对','库存分配','聚水潭授权','翱象授权'}-touched))
        walk.result['passed']=True
    finally:
        walk.ax.proceed.set()
        walk.timer.stop()
        dump(run.root/'exercise-result.json',walk.result)
