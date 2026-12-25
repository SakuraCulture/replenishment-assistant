"""Synthetic extension of the isolated attainment replay. No platform actions."""
import time
from unittest.mock import patch
from PySide6.QtCore import QTimer,Qt
from PySide6.QtWidgets import QFileDialog,QMessageBox
from PySide6.QtTest import QTest
from strategy_metrics_ui import Metrics
from strategy_metrics import group,summarize
from warehouse_routing import MATCHED
from business_pool import freeze


def exercise(run):
    run.init(4,120)
    m=run.m
    run.snap('有效策略入口')
    data={}
    observed={}
    for (s,k),rr in m.lookup.items():
        daily=observed.setdefault(s,dict(store=s,account_binding={'merchant_code':'QA'},
                       effective_settings=dict(product_holding=dict(day=m.day,items={})),rows=[]))
        daily['effective_settings']['product_holding']['items'][k]=rr
        n=int(k)%4
        x=dict(E=k,B=s,BD=6,AU='河北仓',S='启用',K=10 if n==0 else 0,J=5 if n==1 else 0,L=0,N=0,
               AS=0,_candidate_qty=0,_source='资料匹配',_meta=dict(match=MATCHED,admission={'reasons':[]},
                    export_status='正常',new_product_source=dict(state='排除' if n==2 else '未入选')),
               _product_limit=dict(upper=12,legal=12),_product_holding=dict(minimum=8,arranged_value=0 if n!=1 else 6))
        freeze(x,m.day)
        daily['rows'].append(x)
        data[s,k]=dict(m.data[s,k],supply='河北仓',pack_step=6,position=x['K'],low=8,high=12,rule_issue='',issue='',state='已达成' if not n else '未达下限')
    run.check('有效店品',len(data)==480,len(data))
    errors=[]
    lines=[]
    timer=QTimer(run.win)
    def handle():
        dialog=run.app.activeModalWidget()
        if isinstance(dialog,QMessageBox):
            errors.append(dialog.text())
            dialog.reject()
        if not isinstance(dialog,Metrics):return
        if lines:return
        try:
            lines.extend(dialog.lines)
            run.check('按策略批次',len(dialog.groups)==1,len(dialog.groups))
            run.snap('批次归属',dialog)
            for axis,count in [(2,120),(1,4)]:
                dialog.axis.setCurrentIndex(axis)
                run.check('分组',len(dialog.groups)==count,len(dialog.groups))
                run.snap('汇总'+str(axis),dialog)
            view=dialog.grid
            QTest.mouseClick(view.viewport(),Qt.MouseButton.LeftButton,pos=view.visualRect(view.model().index(0,0)).center())
            run.check('下钻',len(dialog.scope)==120,len(dialog.scope))
            dialog.mark(True)
            dialog.back.click()
            model=dialog.details.rows
            run.check('跨页',model.pages>=2,model.pages)
            model.show_page(model.pages)
            model.setData(model.index(model.rowCount()-1,0),Qt.CheckState.Checked,Qt.ItemDataRole.CheckStateRole)
            dialog.selection.click()
            run.check('筛选勾选',len(dialog.scope)==121,len(dialog.scope))
            run.snap('跨页勾选',dialog)
            with patch.object(QFileDialog,'getSaveFileName',return_value=(str(run.out/'勾选.xlsx'),'')):
                dialog.export_btn.click()
            run.check('保存', (run.out/'勾选.xlsx').is_file(),dialog.count.text())
            dialog.filter.setCurrentIndex(3)
            run.check('限制重铺',len(dialog.visible) in (30,31),len(dialog.visible))
            # Repeat a local refresh containing identical rule identities.
            m.lookup={pair:list(rules) for pair,rules in m.lookup.items()}
            dialog.accept()
        except BaseException:
            import traceback
            errors.append(traceback.format_exc())
            dialog.reject()
    timer.timeout.connect(handle)
    timer.start(120)
    with patch.object(m,'capture_items',return_value=observed),patch.object(m,'data',data):
        m.metrics_btn.menu().actions()[0].trigger()
    timer.stop()
    if errors:raise AssertionError(errors)
    run.check('带回勾选',len(m.ticked)==121,len(m.ticked))
    total=summarize(lines)
    run.check('分母与增量',(total[9],total[12],total[22])==('50.00%','50.00%',720),str(total))
    from dataclasses import replace
    start=time.monotonic()
    big=[replace(lines[j%120],store=str(i),shop='样本'+str(i),sku=str(j),source='group'+str(j%20))
         for i in range(180) for j in range(898)]
    dlg=Metrics(m,big,0)
    dlg.show()
    try:
        QTest.qWait(220)
        run.snap('规模汇总',dlg)
        for axis,n in enumerate([20,180,898]):
            t=time.monotonic()
            dlg.axis.setCurrentIndex(axis)
            run.check('规模汇总'+str(axis),len(dlg.values)==n and sum(x[2] for x in dlg.values.values())==161640,
                      [len(dlg.values),len(dlg.by),time.monotonic()-t])
        run.check('规模明细',len(dlg.by)==161640,time.monotonic()-start)
    finally:dlg.close()
