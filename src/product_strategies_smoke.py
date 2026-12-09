"""Windows workflow screenshots from the real application on an isolated test database."""
from contextlib import closing
from datetime import date, timedelta
import json
import os
from pathlib import Path
import sys
import time
import traceback

from openpyxl import Workbook
from PySide6.QtCore import QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel

import batch_service
from configuration_home import open_view
from history_ui import ArchiveDialog
from preissue_ui import FinalListDialog
import product_strategies as policies
from product_strategy_ui import TAB
import result_semantics as sem
from version_info import diagnostic
import warehouse_catalog
from app_defaults import WAREHOUSES


def seed(win, root):
    from aoxiang_directory import atomic_json, directory_version
    from store_parameter_import import base
    from store_profiles import Repository, prepare

    stores = {'QA01':'演示义堂店','QA02':'演示琅琊古城店'}
    directory = [{'code':code,'name':name,'source_rows':[n]} for n,(code,name) in enumerate(stores.items(),2)]
    atomic_json(win.work_repository.path.parent/'aoxiang/store-directory.json',
                {'schema':1,'items':directory,'version':directory_version(directory)})
    profiles = Repository(win.work_repository.path)
    profiles.commit(profiles.initialize_plan(),'验收人员')
    changes = [{'code':code,'values':{'province':'山东省','city':'临沂市','district':'演示区',
                                    'store_type':'标准店' if index==0 else 'MINI','status':'营业中'}}
               for index,code in enumerate(stores)]
    profiles.commit(prepare(profiles.snapshot(),changes),'验收人员')
    configs = {code:base() for code in stores}
    for i, record in enumerate(configs.values()):
        record['ui'].update(primary='河北仓' if not i else '山东仓',secondary='山东仓' if not i else '河北仓',
                            mode=1 if not i else 2,amount='' if not i else '80')
    win.work_repository.save_stores(configs)
    products = [('000101','演示矿泉水1.5L',2,6),('000102','演示柠檬饮料500ml',3,4),
                ('000103','演示饮用水550ml',2,1),('000104','演示气泡水330ml',3,2)]
    catalogs = {}
    for warehouse in WAREHOUSES:
        path = root / (warehouse+'.xlsx')
        with closing(Workbook()) as book:
            s = book.active
            s.append([*warehouse_catalog.REQUIRED,'商品标签','商品名称','商品单位','商品条码'])
            for i,(sku,name,price,step) in enumerate(products):
                s.append([sku,'饮品',price,step,'启用',120 if i!=1 else 8,'',name,'件',str(6900000000000+i)])
            book.save(path)
        value = warehouse_catalog.import_catalog(path,warehouse)
        win.catalog_repository.save(value)
        win.current_warehouse_adopted(value)
        catalogs[warehouse] = value
    path = root/'门店补货建议.xlsx'
    with closing(Workbook()) as book:
        s = book.active
        s.append(['仓库/门店编码','仓库/门店名称','商品编码','商品名称','商品条码','基础单位',
                  '日销','周销','月销','可用库存','在途库存','缺货天数（天）','补货状态'])
        for code,name in stores.items():
            for i,(sku,product,_,_) in enumerate(products):
                speed, count, inbound = ((1,8,4),(0,1,1),(2,0,0),(0,30,0))[i]
                s.append([code,name,sku,product,str(6900000000000+i),'件',speed,speed*7,speed*30,count,inbound,0,'正常'])
        book.save(path)
    input_data = batch_service.load([str(path)],win.catalog_repository)
    win.loaded_ok(input_data)
    repo = policies.Repository(win.work_repository.path)
    day = win.job_day
    earlier = (date.fromisoformat(day)-timedelta(days=6)).isoformat()
    later = (date.fromisoformat(day)+timedelta(days=4)).isoformat()
    known = {sku:{'name':name,'unit':'件'} for sku,name,_,_ in products}
    entries = [
        dict(name='长期 · 饮品基础保障',store='QA01',sku='000101',unit='件',minimum=12,start=earlier,
             end=None,reason='重点引流商品'),
        dict(name='节日 · 饮用水保障',store='QA01',sku='000103',unit='件',minimum=36,start=day,
             end=later,reason='高频缺货商品'),
        dict(name='门店 · 气泡水陈列保障',store='QA02',sku='000104',unit='件',minimum=24,start=earlier,
             end=None,reason='门店经营要求'),
    ]
    proposal = repo.preview(entries,stores,known,day)
    assert len(repo.save(proposal,stores,known,'验收人员'))==3
    return repo, stores


def start_smoke(app, win, args):
    root = Path(args[0]).resolve()
    if (Path(app.data_root).resolve() != root/'settings' or win.work_repository.path.resolve()!=root/'settings/workbench.sqlite3'
        or Path(os.environ['LOCALAPPDATA']).resolve() != root/'local'
        or json.loads((root/'synthetic.json').read_text('utf-8')) != {'synthetic':True,'live_platform':False}):
        raise ValueError('需要隔离的合成验收资料')
    mode = args[1] if len(args)>1 else 'workflow'
    report = {**diagnostic(), 'passed':False, 'mode':mode,'frozen':bool(getattr(sys,'frozen',False)),
              'checks':[], 'images':[]}
    faults = []

    def check(condition, message):
        if not condition:
            raise AssertionError(message)
        report['checks'].append(message)

    def wait(predicate, message, timeout=24):
        until = time.monotonic()+timeout
        while time.monotonic()<until and not predicate() and not faults:
            QTest.qWait(25)
        check(predicate() and not faults, message if not faults else message+' '+str(faults))

    def shot(name, widget=win):
        app.processEvents()
        check(widget.grab().save(str(root/(name+'.png'))),'截图 '+name)
        report['images'].append(name+'.png')

    def modal(action, handlers):
        remaining = list(handlers)
        prior = app.activeModalWidget()
        timer = QTimer()
        timer.setInterval(25)
        end = time.monotonic()+16
        def visit():
            d = app.activeModalWidget()
            if d is None or d is prior:
                return
            if remaining and (remaining[0][0] in d.windowTitle() or remaining[0][0]==d.objectName()):
                _, handle = remaining.pop(0)
                try:
                    handle(d)
                except Exception:
                    faults.append(traceback.format_exc())
                    d.reject()
            elif time.monotonic()>end:
                faults.append('意外窗口 '+d.windowTitle())
                d.reject()
        timer.timeout.connect(visit)
        timer.start()
        try:
            action()
        finally:
            timer.stop()
        assert not remaining and not faults, ([item[0] for item in remaining],faults)

    def prep_modal(d):
        shot('07-本批生效策略',d)
        d.reject()

    def exercise():
        try:
            for name in ('scheduled','aoxiang_workflows','jst_generator','timed_workbench'):
                getattr(win,name).timer.stop()
            win.scheduled.trigger_stop.set()
            if win.scheduled.trigger_thread:
                win.scheduled.trigger_thread.join(5)
            wait(lambda:not win.scheduled.reader,'本机隔离资料库启动')
            dpi = win.devicePixelRatioF()
            win.resize(round(1920/dpi),round(1080/dpi))
            report['dpi'] = dpi
            repo, stores = seed(win,root)
            open_view(win,'parameters',TAB)
            page = win.configuration_scenes['parameters'].tabs.views[TAB]
            check(page.board.model.rowCount()==3,'补货策略中心显示真实存储的策略')
            def edit_new(d):
                d.store_picker.select(stores)
                d.picks.show_page('选择商品')
                d.product_picker.search.setText('6900000000000')
                d.product_picker.rebuild()
                check(d.product_picker.matches==['000101'],'按条码定位同编码跨仓商品')
                d.product_picker.search.clear()
                d.product_picker.rebuild()
                d.product_picker.select(('000101','000102'))
                d.picks.show_page('目标与有效期')
                d.name.setText('重点商品 · 每周库存保障')
                d.reason.setText('提升引流商品可售水平')
                d.actor.setText('验收人员')
                d.table.item(0,3).setText('24')
                d.table.item(1,3).setText('18')
                shot('02-新建策略',d)
                d.review_button.click()
            def confirm_new(d):
                check(len(d.proposal['pairs'])==4 and len(d.proposal['changes'])==4
                      and any(x['overlap'] for x in d.proposal['pairs']),'多门店多商品差异显示重叠')
                shot('03-创建差异预览',d)
                d.save.click()
            modal(page.add.click,[('productStrategyEditor',edit_new),('productStrategyPreview',confirm_new)])
            check(len(repo.list())==7,'通过原生入口按四个门店商品组合保存')
            entry = next(p for p in repo.list() if p['store']=='QA01' and p['sku']=='000101' and p['minimum']==24)
            page.board.focus(entry['id'])
            def edit_one(d):
                check(d.entry['revision']==1,'编辑读取当前保存版本')
                d.table.item(0,3).setText('30')
                shot('04-编辑已有策略',d)
                d.review_button.click()
            modal(lambda:page.perform(lambda:page.edit('edit')),
                  [('productStrategyEditor',edit_one),('productStrategyPreview',lambda d:d.save.click())])
            check(repo.history(entry['id'])[0]['minimum']==30,'单条编辑保留历史版本')
            chosen = [p['id'] for p in repo.list() if p['sku']=='000102']
            page.board.model.checked = set(chosen)
            page.board.model.selection_changed()
            def edit_batch(d):
                d.count.setText('20')
                shot('05-批量调整',d)
                d.accept()
            def preview_batch(d):
                check(len(d.proposal['pairs'])==2,'批量调整作用于勾选的两个策略')
                shot('06-批量差异预览',d)
                d.save.click()
            modal(page.bulk_button.click,[('productStrategyBatch',edit_batch),('productStrategyPreview',preview_batch)])
            page.board.clear()
            page.board.focus(entry['id'])
            QTest.qWait(90)
            summary = page.board.summary
            live = [child for child in summary.content.findChildren(QLabel)
                    if child.isVisible()]
            check(len(live)==summary.form.count(),'策略详情只渲染当前选中行')
            shot('01-商品经营策略主界面')
            win.show_section(1)
            win.navigate(0)
            controls = win.daily_desk.prepare.controls
            QTest.qWait(115)
            win.daily_desk.prepare.controls_scroll.ensureWidgetVisible(controls.strategy_button)
            check(controls.strategy_button.isEnabled() and '2 家' in controls.strategy_note.original,'数据准备按两店显示生效策略摘要')
            modal(controls.strategy_button.click,[('本批生效商品经营策略',prep_modal)])
            win.navigate(1)
            win.store_table.focus_key('QA01')
            QTest.qWait(90)
            wait(lambda:'3 款' in win.daily_desk.stores.product_status.original,'门店与参数显示本店策略数量')
            shot('08-门店与参数策略摘要')
            win.start_calculation()
            wait(lambda:win.worker is None and len(win.results)==2,'从日常工作台真实启动两店计算',50)
            check(sorted(p['minimum'] for p in win.results['QA01']['effective_settings']['product_holding']['items']['000101'])==[12,30],
                  '作业结果留存采用策略')
            record = next(row for row in win.results['QA01']['rows'] if row['E']=='000101')
            check(record['_product_holding']['minimum']==30 and sem.order_quantity(record)==18,
                  '河北仓一款只形成一次下限，实际扣除现货及在途后安排 18 件')
            win.navigate(4)
            QTest.qWait(125)
            modal(win.daily_desk.review.strategy_impact.click,
                  [('productStrategyImpact',lambda d:(shot('09-商品策略影响摘要',d),d.reject()))])
            final = FinalListDialog(win,tuple(stores))
            final.show()
            final.column_view.setCurrentText('商品经营策略')
            final.quick_list.setCurrentItem(final.quick_items['product_holding'])
            QTest.qWait(100)
            check(final.proxy.rowCount()==6,'最终清单专项分组只显示命中策略商品')
            shot('10-最终清单策略专项字段',final)
            final.reject()
            final.deleteLater()
            expected = win.orders.head(win.job_day,'QA01')
            check(expected is None,'测试签发前无原单')
            payload = win.snapshot()
            win.orders.confirm(payload,['QA01'],None,{'QA01':None})
            head = win.orders.head(win.job_day,'QA01')
            head = {**head,'warehouse':'河北仓','store_name':stores['QA01']}
            archive = ArchiveDialog(win,head)
            archive.show()
            wait(lambda:archive.selected is not None,'读取本次真实签发快照')
            archive.open_evidence('000101')
            audit = archive.children_views[2]
            wait(lambda:audit.loaded_key is not None and '提高至' in audit.reason.text(),'历史决策显示当时实际采用的目标')
            shot('11-历史决策策略依据',archive)
            audit.select_scope('数量形成过程')
            wait(lambda:audit.loaded_key and audit.loaded_key[0]=='数量形成过程','历史数量节点读回')
            names = [e[0] for e in audit.model.rows]
            check(names.index('策略介入前自动安排') < names.index('指定策略经箱规与供货')
                  < names.index('商品策略预算后安排'),'历史按实际顺序呈现原安排、供货与预算后节点')
            shot('12-历史数量形成过程',archive)
            archive.reject()
            report['passed'] = True
        except Exception:
            report['error'] = traceback.format_exc()
            shot('未通过-'+mode)
        finally:
            (root/(mode+'.json')).write_text(json.dumps(report,ensure_ascii=False,indent=2),'utf-8')
            win.job_dirty = False
            win._discard_close = True
            win.close()
            QTimer.singleShot(750,lambda:app.exit(0 if report['passed'] else 1))

    app.setQuitOnLastWindowClosed(False)
    QTimer.singleShot(350,exercise)
