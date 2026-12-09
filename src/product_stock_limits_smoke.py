"""Native acceptance of inventory limits, confined to a disposable workbench."""
from contextlib import closing
from datetime import date, timedelta
import json
import os
from pathlib import Path
import sys
from time import monotonic
import traceback

from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QPushButton, QTextBrowser

from app_defaults import WAREHOUSES
from batch_service import calculate_store
from configuration_home import open_view
from engine import config
from history_ui import ArchiveDialog
from preissue_ui import FinalListDialog, QUANTITY, REASON
from product_bounds_ui import Bounds
from product_holding_workbench import open_batch, show_impact
from product_stock_limits import limit_candidates, validate
from product_strategies import Repository, active_range, attach
from product_strategies_smoke import example, stores
from product_strategy_scope import PRODUCT, STORE
from product_strategy_ui import TAB, readonly_rows
from result_semantics import order_quantity
from version_info import MODEL_VERSION, diagnostic

SHOP, A, B, C = 'QA01','000001','000002','000003'


def calculation(win, day):
    items = [('验收饮用水 1.5L', A, 8, 4, 6, WAREHOUSES[0]),
             ('验收柠檬茶 500ml', B, 4, 2, 6, WAREHOUSES[0]),
             ('验收纯净水 550ml', C, 0, 0, 12, WAREHOUSES[1])]
    normalized = []
    for name, sku, stock, transit, step, warehouse in items:
        row = dict(A='义堂店（验收）', B=SHOP, D=name, E=sku, G='瓶', H=4, I=28, J=120,
                   K=stock, L=transit, N=0, O=step, V=2.8, S='启用', U='快销', AU=warehouse,
                   AB=.2,AC=.4,AD=.3,
                   _source='资料匹配', AT='无有效拒收记录')
        meta = dict(match='商品编码精确匹配',blocking=[],notes=[],category='快销',warehouse_available=120,
                    product_tags='',product_tags_known=True,export_status='正常',export_row=len(normalized)+2)
        normalized.append((row,meta))
    loaded = dict(normalized=normalized,config=config(),stores={SHOP:'义堂店（验收）'},hashes={})
    job = dict(warehouses={w:(8,5) for w in WAREHOUSES},exception=True,budget=None)
    with closing(win.work_repository.connect()) as db:
        attach(db,{SHOP:job},day)
    return calculate_store(loaded,SHOP,job,None)


def start_smoke(app, win, args):
    root=Path(args[0]).resolve()
    if (Path(app.data_root).resolve()!=root/'settings'
        or win.work_repository.path.resolve()!=root/'settings/workbench.sqlite3'
        or Path(os.environ['LOCALAPPDATA']).resolve()!=root/'local'
        or json.loads((root/'synthetic.json').read_text('utf-8'))!={'synthetic':True,'live_platform':False}):
        raise ValueError('需要隔离的本地库存策略验收资料')
    mode=args[1] if len(args)>1 else 'workflow'
    report={**diagnostic(),'passed':False,'mode':mode,'frozen':bool(getattr(sys,'frozen',False)),
            'checks':[],'images':[],'fixture':'隔离的门店与商品资料，未连接生产平台'}
    errors=[]
    saved_hook=sys.excepthook
    def failure(kind, error, tb):
        errors.append(''.join(traceback.format_exception(kind,error,tb)))
    sys.excepthook=failure
    progress_file=root/'progress.txt'
    progress_file.write_text('',encoding='utf-8')

    def step(text):
        with progress_file.open('a',encoding='utf-8') as stream:
            stream.write(text+'\n')

    def check(ok, text):
        if not ok:
            raise AssertionError(text)
        report['checks'].append(text)
        step(text)

    def wait(test, text, seconds=26):
        end=monotonic()+seconds
        while not test() and not errors and monotonic()<end:
            QTest.qWait(25)
        check(test() and not errors, errors[-1] if errors else text)

    def shot(name, widget=win):
        QTest.qWait(100)
        assert widget.grab().save(str(root/(name+'.png'))), name
        report['images'].append(name+'.png')

    def modal(action, name, handle):
        step('进入 '+name)
        prior=app.activeModalWidget()
        captured=[]
        timer=QTimer()
        started=monotonic()

        def inspect():
            dialog=app.activeModalWidget()
            if dialog is None or dialog is prior or dialog in captured:
                return
            if name in (dialog.objectName(),dialog.windowTitle()):
                captured.append(dialog)
                timer.stop()
                try:
                    handle(dialog)
                except Exception:
                    errors.append(traceback.format_exc())
                    dialog.reject()
            elif monotonic()-started>34:
                errors.append('意外窗口 '+dialog.windowTitle())
                dialog.reject()

        timer.timeout.connect(inspect)
        timer.start(25)
        try:
            action()
        finally:
            timer.stop()
        check(bool(captured) and not errors, errors[-1] if errors else '打开 '+name)

    def rewrite_final(dialog, row, column, value):
        model=dialog.model
        assert model.setData(model.index(row,column),str(value),Qt.ItemDataRole.EditRole)

    def exercise():
        final_view=history=None
        try:
            stores(win)
            win.showMaximized()
            QTest.qWait(120)
            report['dpi']=win.devicePixelRatioF()
            report['viewport']=[round(win.width()*report['dpi']),round(win.height()*report['dpi'])]
            day=win.job_day
            for wh in WAREHOUSES:
                catalog=example(wh,day)
                win.catalog_repository.save(catalog)
                win.current_warehouse_adopted(catalog)
            repo=Repository(win.work_repository.path)
            shop_names={SHOP:'义堂店（验收）','QA02':'琅琊古城店（验收）','QA03':'五莲店（验收）'}
            known={sku:{'name':name,'unit':'瓶'} for sku,name in
                   [(A,'验收饮用水 1.5L'),(B,'验收柠檬茶 500ml'),(C,'验收纯净水 550ml')]}
            rules=[(SHOP,A,12,24),(SHOP,B,None,10),(SHOP,C,None,0),
                   ('QA02',A,6,None),('QA03',A,12,36)]
            requests=[dict(store=s,sku=k,minimum=lo,maximum=hi,reason='隔离验收 · 货盘库存规模控制',
                           name=f'{shop_names[s]}库存规则') for s,k,lo,hi in rules]
            proposal=repo.preview(requests,shop_names,known,day)
            check(not proposal['notices'],'预置实际仓商品和经营策略')
            saved=repo.save(proposal,shop_names,known,'验收人员')
            one=next(rule for rule in saved if rule['store']==SHOP and rule['sku']==A)
            open_view(win,'parameters',TAB)
            panel=win.configuration_scenes['parameters'].tabs.views[TAB]
            scoped=panel.views.views[STORE]
            wait(lambda:scoped.scope==SHOP and scoped.ready and len(scoped.saved)==3 and panel.manager.data is not None,
                 '按门店管理读取三类限制')
            scoped.board.focus(one['id'])
            shot('01-按门店管理库存上下限')
            product=panel.views.show_page(PRODUCT)
            product.sku_input.setText(A)
            product.open_code()
            wait(lambda:product.ready and len(product.saved)==3,'按商品管理联动同一台账')
            product.board.focus(one['id'])
            shot('02-按商品管理库存上下限')
            scoped=panel.views.show_page(STORE)
            wait(lambda:scoped.ready and one['id'] in scoped.in_filter,'返回门店范围')
            scoped.check((one['id'],))

            def batch(dialog):
                bounds=dialog.findChild(Bounds)
                choice,number=bounds.controls['maximum']
                choice.setCurrentIndex(choice.findData('set'))
                number.setText('30')
                shot('03-批量只设置最高持有量',dialog)
                next(b for b in dialog.findChildren(QPushButton) if b.text()=='应用到待修改清单').click()

            def commit(dialog):
                dialog.actor.setText('验收人员')
                assert dialog.save.isEnabled(),dialog.errors
                dialog.save.click()

            modal(scoped.uniform,'productBoundsBatch',batch)
            modal(scoped.save,'productStrategyPreview',commit)
            wait(lambda:scoped.ready and scoped.saved[one['id']].get('maximum')==30,
                 '只改上限，用原策略编号新增版本')
            check(active_range(repo.list((SHOP,),sku=A),day)==(12,30),'批量保留原下限 12')
            scoped.check((one['id'],))

            def clear(dialog):
                assert dialog.findChild(Bounds).values()=={'maximum':None}
                shot('04-清除指定上限',dialog)
                next(b for b in dialog.findChildren(QPushButton) if b.text()=='应用到待修改清单').click()

            modal(lambda:scoped.uniform(clear_upper=True),'productBoundsBatch',clear)
            modal(scoped.save,'productStrategyPreview',commit)
            wait(lambda:scoped.ready and scoped.saved[one['id']].get('maximum') is None,'显式清除上限')
            check(active_range(repo.list((SHOP,),sku=A),day)==(12,None),'清除后下限仍为 12')

            def conflict(dialog):
                assert dialog.errors and not dialog.save.isEnabled()
                assert any('下限 12 > 上限 6' in error['reason'] for error in dialog.errors)
                shot('05-上下限冲突预览',dialog)
                dialog.reject()

            end=(date.fromisoformat(day)+timedelta(days=2)).isoformat()
            modal(lambda:panel.review([dict(store=SHOP,sku=A,maximum=6,end=end,reason='验收临时收紧')]),
                  'productStrategyPreview',conflict)
            current=scoped.saved[one['id']]
            modal(lambda:panel.review([dict(id=current['id'],expected=current['revision'],maximum=24)]),
                  'productStrategyPreview',commit)

            step('开始计算并核对限量')
            result=calculation(win,day)
            step('完成计算，写入验收工作台')
            win.results={SHOP:result}
            win.states={SHOP:{'name':'义堂店（验收）','state':'已完成','error':''}}
            win.input_dirty=False
            positive,carton,stop=result['rows']
            check([order_quantity(d) for d in result['rows']]==[12,0,0],'真实计算按 12、0、0 安排')
            check((carton['_product_limit']['room'],carton['BD'],carton['_product_limit']['legal'])==(4,6,0),
                  '仓箱规 6，剩余空间 4，自动补 0')
            modal(lambda:open_batch(win,(SHOP,)),'本批生效商品经营策略',
                  lambda dialog:(shot('11-本批冻结策略',dialog),dialog.reject()))
            modal(lambda:show_impact(win,(SHOP,)),'商品经营策略影响摘要',
                  lambda dialog:(shot('12-库存限制影响摘要',dialog),dialog.reject()))

            final_view=FinalListDialog(win,(SHOP,))
            final_view.show()
            final_view.column_view.setCurrentText('商品经营策略')
            final_view.left_toggle.setChecked(False)
            final_view.right_toggle.setChecked(False)
            shot('06-最终清单库存策略字段',final_view)
            bar=final_view.table.horizontalScrollBar()
            bar.setValue(bar.maximum())
            shot('06b-最终清单减量与库存位置',final_view)
            bar.setValue(0)
            final_view.left_toggle.setChecked(True)
            final_view.right_toggle.setChecked(True)
            final_view.quick_list.setCurrentItem(final_view.quick_items['product_limit_carton'])
            wait(lambda:final_view.proxy.rowCount()==1,'按上限空间不足一箱筛出唯一商品')
            final_view.table.selectRow(0)
            for browser in final_view.right.findChildren(QTextBrowser):
                block=browser.document().find('最高允许新增补货量')
                if not block.isNull():
                    browser.setTextCursor(block)
                    browser.ensureCursorVisible()
            shot('07-箱规限制案例',final_view)

            primary={**positive,'_candidate_qty':6,'_execution_qty':6}
            secondary={**positive,'AU':WAREHOUSES[1],'BD':3,'_candidate_qty':12,'_execution_qty':12}
            group={**result,'rows':[secondary,primary],'supply_route':{'primary':WAREHOUSES[0],'secondary':WAREHOUSES[1]}}
            limit_candidates(group)
            validate(group)
            quantities=[order_quantity(d) for d in (primary,secondary)]
            check(quantities==[6,6],'双仓合计共享一档数量空间')
            view=[(d['AU'],d['K'],d['L'],d['_product_limit']['upper'],d['_product_limit']['room'],
                   d['BD'],order_quantity(d)) for d in (primary,secondary)]
            modal(lambda:readonly_rows(win,'双仓共享上限 · 隔离验收',
                        ('仓库','同店可用库存','同店有效在途','同店库存上限','共享剩余空间','出库箱规','安排数量'),
                        [*view,('合计',8,4,24,12,'—',sum(quantities))],
                        '同一门店商品统一计入初始库存及在途，核对河北仓和山东仓的新增合计。',
                        (140,124,124,124,124,110,130)),
                  '双仓共享上限 · 隔离验收',lambda dialog:(shot('08-双仓共享上限案例',dialog),dialog.reject()))

            final_view.quick_list.setCurrentItem(final_view.quick_items['all'])
            row=final_view.model.positions[SHOP,A]
            final_view.table.setCurrentIndex(final_view.proxy.mapFromSource(final_view.model.index(row,QUANTITY)))
            rewrite_final(final_view,row,QUANTITY,18)
            rewrite_final(final_view,row,REASON,'隔离验收 · 经复核允许本单应急多一箱')
            final_view.preview()
            wait(lambda:final_view.prepared is not None,'生成逐项签发前确认')
            confirm=next(final_view.review.item(i,0) for i in range(final_view.review.rowCount())
                         if final_view.review.item(i,0).data(Qt.ItemDataRole.UserRole+1)=='product_upper')
            final_view.confirm_all.setChecked(True)
            check(confirm.checkState()==Qt.CheckState.Unchecked and not final_view.apply_btn.isEnabled(),
                  '人工上限例外须单独勾选，泛用全选不能授权')
            shot('09-人工突破上限单独确认',final_view)
            confirm.setCheckState(Qt.CheckState.Checked)
            check(final_view.apply_btn.isEnabled(),'单项风险确认后可应用')
            final_view.apply()
            wait(lambda:final_view.outcome is not None,'实际应用最终数量')
            output=final_view.outcome['results'][SHOP]
            payload=dict(schema=1,model_version=MODEL_VERSION,day=day,results={SHOP:output},
                         states=win.states,input_dirty=False,profile=None)
            signed,=win.orders.confirm(payload,[SHOP],None,{SHOP:None},headers_only=True)
            p=next(p for p in repo.list((SHOP,),sku=A))
            draft=repo.preview([dict(id=p['id'],expected=p['revision'],maximum=48)],shop_names,known,day)
            repo.save(draft,shop_names,known,'验收人员')
            head=next(h for h in signed['warehouse_heads'] if h['warehouse']==WAREHOUSES[0])
            history=ArchiveDialog(win,head)
            history.show()
            wait(lambda:history.selected is not None or history.note.original.startswith('读取失败'),
                 '接收正式签发后留存快照')
            check(history.selected is not None,history.note.original)
            history.open_evidence(A)
            audit=history.children_views[2]
            wait(lambda:audit.loaded_key==('决策总览',A),'决策总览读取原上限与人工例外')
            shot('10-签发历史决策依据',history)
            original=win.orders.get(day,SHOP)['payload']['result']['rows'][0]
            check((original['_product_limit']['upper'],order_quantity(original))==(24,18),
                  '修改当前上限为48，历史仍保留24与拟签发18')
            report['passed']=True
        except Exception:
            report['error']=traceback.format_exc()
            shot('未通过-'+mode)
        finally:
            sys.excepthook=saved_hook
            if history is not None:
                history.close()
            if final_view is not None:
                final_view.dirty=False
                final_view.close()
            (root/(mode+'.json')).write_text(json.dumps(report,ensure_ascii=False,indent=2),'utf-8')
            win.job_dirty=False
            win._discard_close=True
            win.close()
            QTimer.singleShot(650,lambda:app.exit(0 if report['passed'] else 1))
    app.setQuitOnLastWindowClosed(False)
    QTimer.singleShot(330,exercise)
