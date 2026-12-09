"""Exercise the native catalog and strategy workspaces with isolated settings."""
from contextlib import closing
from datetime import date, timedelta
import json
import os
from pathlib import Path
import sys
import time
import traceback

from PySide6.QtCore import QDate, QTimer, Qt
from PySide6.QtTest import QTest

from app_defaults import WAREHOUSES
from configuration_home import open_view
from product_strategies import Repository, active_max
from product_strategy_scope import ALL, NEW_AMOUNT, PRODUCT, STORE
from product_strategy_ui import TAB
from version_info import diagnostic
from warehouse_catalog import revision


def stores(win):
    from aoxiang_directory import atomic_json, directory_version
    from store_profiles import Repository, prepare
    rows = [{'code':code,'name':name,'source_rows':[i]} for i,(code,name) in enumerate(
        [('QA01','义堂店（验收）'),('QA02','琅琊古城店（验收）'),('QA03','五莲店（验收）')],2)]
    target = win.work_repository.path.parent/'aoxiang/store-directory.json'
    atomic_json(target,{'schema':1,'items':rows,'version':directory_version(rows)})
    repo = Repository(win.work_repository.path)
    repo.commit(repo.initialize_plan(),'验收人员')
    repo.commit(prepare(repo.snapshot(),[
        {'code':x['code'],'values':{'province':'山东省','city':'临沂市' if i<2 else '日照市',
                                   'district':'验收区','store_type':'标准店' if i!=2 else 'MINI','status':'营业中'}}
        for i,x in enumerate(rows)]),'验收人员')


def example(wh, day):
    is_hb = wh == WAREHOUSES[0]
    items = {}
    for i in range(1,226):
        sku = f'{i:06}'
        name = {1:'验收饮用水 1.5L',2:'验收柠檬茶 500ml',3:'验收纯净水 550ml',4:'验收待核商品'}.get(i,f'验收商品 {i:03}')
        items[sku] = {'商品编码':sku,'商品名称':name,'分类':'饮品' if i<5 else '休闲食品',
                      '出库箱规':6 if is_hb else 12,'标准装箱数量':12 if is_hb else 24,'基本售价':2.8,
                      '商品状态':'启用','可用数':120,'商品单位':'瓶' if i!=4 else '',
                      '商品条码':f'6912345{i:06}' if i!=4 else '',
                      '商品标签':('必卖清单,重点' if is_hb else '重点') if i<=3 else '',
                      '采购单价':2.1 if is_hb else 2.3,'颜色及规格':'单瓶','虚拟分类':'',
                      '首次入库时间':day}
    return {'schema':1,'warehouse':wh,'revision':revision(items),'items':items,
            'imported_at':day+'T19:40:00','catalog_details':['采购单价','颜色及规格'],
            'source_path':f'{wh}-本地验收.xlsx','source_sha256':'fixture','sheet':'Sheet1',
            'kind':'jst_full_archive','first_inbound_column':True,'source_rows':len(items),
            'quarantined':[],'quarantine_count':0}


def image_mode(root):
    path = root/'read-only-inputs.json'
    return json.loads(path.read_text('utf-8')) if path.is_file() else None


def start_smoke(app, win, args):
    root = Path(args[0]).resolve()
    if (Path(app.data_root).resolve() != root/'settings'
        or win.work_repository.path.resolve() != root/'settings/workbench.sqlite3'
        or Path(os.environ['LOCALAPPDATA']).resolve() != root/'local'
        or json.loads((root/'synthetic.json').read_text('utf-8')) != {'synthetic':True,'live_platform':False}):
        raise ValueError('需要隔离的本地验收资料。')
    mode = args[1] if len(args)>1 else 'workflow'
    report = {**diagnostic(),'passed':False,'mode':mode,
              'frozen':bool(getattr(sys,'frozen',False)), 'checks':[], 'images':[]}
    faults = []

    def check(condition, message):
        if not condition:
            raise AssertionError(message)
        report['checks'].append(message)

    def wait(condition, message, seconds=24):
        until = time.monotonic()+seconds
        while time.monotonic()<until and not condition() and not faults:
            QTest.qWait(20)
        check(condition() and not faults, message if not faults else message+' '+str(faults))

    def shot(name, widget=win):
        QTest.qWait(70)
        assert widget.grab().save(str(root/(name+'.png'))), name
        report['images'].append(name+'.png')

    def modal(action, match, handle):
        prior = app.activeModalWidget()
        taken = []
        timer = QTimer()
        started = time.monotonic()
        def visit():
            dialog = app.activeModalWidget()
            if dialog is None or dialog is prior or dialog in taken:
                return
            if match in (dialog.objectName(),dialog.windowTitle()):
                taken.append(dialog)
                timer.stop()
                try:
                    handle(dialog)
                except Exception:
                    faults.append(traceback.format_exc())
                    dialog.reject()
            elif time.monotonic()-started>30:
                faults.append('意外窗口 '+dialog.windowTitle())
                dialog.reject()
        timer.timeout.connect(visit)
        timer.start(25)
        try:
            action()
        finally:
            timer.stop()
        assert taken and not faults, (match,faults)

    def edit(view, key, amount):
        model = view.board.model
        assert key in model.keys, (key, model.keys)
        assert model.setData(model.index(model.keys.index(key), NEW_AMOUNT), str(amount), Qt.ItemDataRole.EditRole)

    def exercise():
        import catalog_sync_ui
        from catalog_sync import SyncProgress
        from product_catalog import Query
        from product_catalog_filters import Tags
        source = image_mode(root)
        original = catalog_sync_ui.collect_scoped
        repo = Repository(win.work_repository.path)
        day = win.job_day
        try:
            app.setQuitOnLastWindowClosed(False)
            stores(win)
            win.showMaximized()
            report['dpi'] = win.devicePixelRatioF()
            if not source:
                for wh in WAREHOUSES:
                    value = example(wh,day)
                    win.catalog_repository.save(value)
                    win.current_warehouse_adopted(value)
            open_view(win,'product-catalog')
            catalog_page = win.configuration_scenes['product-catalog']
            browser = catalog_page.browser
            wait(lambda: bool(browser.keys) and not browser.query_pending,'目录离线读取持久缓存', 65 if source else 24)
            if source:
                from business_ui import run
                run(win,browser.manager.cache.observe,(source['sales'],),'读取真实翱象单位依据')
                initial = browser.manager.data
                browser.start()
                wait(lambda: browser.manager.data is not initial and not browser.manager.data.enrichment_pending
                     and any(p.observation for p in browser.manager.data.products.values())
                     and not browser.query_pending,'真实翱象单位和条码核对',70)
            catalog = browser.manager.data
            if source:
                available = [sku for sku,p in catalog.products.items() if len(p.sites)==2 and p.unit and
                             p.name!=sku and not p.identity_issue and
                             all(not w.quarantined and w.raw.get('商品状态')=='启用' for w in p.sites.values())]
                compare = next(sku for sku in available if catalog.products[sku].sites['河北仓'].tags !=
                               catalog.products[sku].sites['山东仓'].tags and
                               catalog.products[sku].sites['河北仓'].outbound != catalog.products[sku].sites['山东仓'].outbound)
                a,b,c = [compare,*[sku for sku in sorted(available) if sku!=compare][:2]]
                bad = next(sku for sku,p in catalog.products.items() if not p.unit and not p.identity_issue)
            else:
                a,b,c,bad = '000001','000002','000003','000004'
            shot('06-公共商品目录')
            filters = browser.filters
            category = catalog.products[a].sites[WAREHOUSES[0]].category
            filters.category.setCurrentIndex(filters.category.findData(category))
            wait(lambda: not browser.query_pending and a in browser.in_scope,'按真实原始类目筛选')
            shot('08-原始商品类目筛选')

            def tags(dlg):
                known = sorted(catalog.products[a].sites[WAREHOUSES[0]].tags or catalog.choices['tags'])
                if len(known)<2:
                    known = sorted(catalog.choices['tags'])[:2]
                for idx in range(dlg.include.count()):
                    if dlg.include.item(idx).text() in known[:2]:
                        dlg.include.item(idx).setCheckState(Qt.CheckState.Checked)
                dlg.mode.setCurrentIndex(dlg.mode.findData('all'))
                dlg.scope.setCurrentIndex(dlg.scope.findData(WAREHOUSES[0]))
                shot('09-标签组合与分仓范围',dlg)
                dlg.apply()
            modal(filters.show_tags,'商品标签组合筛选',tags)
            wait(lambda: not browser.query_pending,'标签查询返回')
            filters.reset()
            filters.search.setText(a)
            wait(lambda: not browser.query_pending and a in browser.in_scope,'精确编码定位分仓差异')
            browser.board.focus(a)
            modal(browser.details,catalog.products[a].name,lambda d:(shot('10-分仓标签价格和箱规',d),d.reject()))
            filters.search.setText(bad)
            wait(lambda: not browser.query_pending and bad in browser.in_scope,'目录保留单位缺失的商品')
            browser.board.focus(bad)
            modal(browser.details,catalog.products[bad].name,lambda d:(shot('13-原始资料待核',d),d.reject()))
            filters.reset()

            if not source:
                after = example(WAREHOUSES[0],day)
                after['items'][a]['商品标签'] = '必卖清单,重点,新增核对标签'
                after['revision'] = revision(after['items'])
                invoked = []
                def collect(session, folder, path, warehouses, purpose, resume, scope, progress, cancel, **kwargs):
                    invoked.append((tuple(warehouses),purpose,kwargs.get('report_unavailable')))
                    progress(SyncProgress('河北仓正在刷新', {'kind':'unavailable','warehouse':'山东仓','message':'隔离验证：连接不可用'}))
                    win.catalog_repository.save(after)
                    progress(SyncProgress('河北仓刷新完成', {'kind':'adopted','ack':{'warehouse':'河北仓'},'catalog':after}))
                    return None
                catalog_sync_ui.collect_scoped = collect
                browser.publications.manager.refresh(WAREHOUSES)
                wait(lambda: win.worker is None and browser.manager.refresh_status.get('河北仓', ('',))[0]=='已刷新',
                     '公共目录双仓入口复用日常补货服务')
                wait(lambda: browser.manager.data.meta['河北仓']['revision']==after['revision'],
                     '成功发布后自动重建索引')
                check(invoked==[(WAREHOUSES,'default_catalog',True)] and
                      browser.manager.data.meta['山东仓']['revision']==catalog.meta['山东仓']['revision'],
                      '失败仓保留最近成功资料')
                shot('07-双仓刷新一仓成功一仓待核')
                catalog_sync_ui.collect_scoped = original
            else:
                shot('07-双仓公共资料版本与刷新入口')

            open_view(win,'parameters',TAB)
            workspace = win.configuration_scenes['parameters'].tabs.views[TAB]
            scope = workspace.views.views[STORE]
            wait(lambda: scope.ready and scope.scope=='QA01','按门店查看现有配置')
            scope.reason.setText('门店货架常备保障')
            def select(dlg):
                wait(lambda: not dlg.browser.query_pending and bool(dlg.browser.keys),'统一选择器可用')
                dlg.browser.check((a,b))
                dlg.browser.filters.search.setText(a)
                wait(lambda: not dlg.browser.query_pending and a in dlg.browser.in_scope,'筛选后已选仍保留')
                check(b in dlg.browser.checked and b not in dlg.browser.in_scope,'跨筛选保留稳定选择')
                for sku,amount in ((a,24),(b,18)):
                    model = dlg.selection
                    assert model.setData(model.index(model.keys.index(sku),4),str(amount),Qt.ItemDataRole.EditRole)
                header = dlg.selected_table.horizontalHeader()
                quantity_right = header.sectionViewportPosition(4) + header.sectionSize(4)
                check(quantity_right <= dlg.selected_table.viewport().width(),
                      '可见选品栏内完整显示可编辑的新下限列')
                shot('11-统一选择器逐商品直接设量',dlg)
                dlg.apply()
            modal(scope.add_entries,'sharedProductPicker',select)
            wait(lambda: len(scope.in_filter)==2,'当前门店承接选择结果和数量')
            shot('04-普通长期策略直接配置')

            def save(name):
                def handler(dlg):
                    check(not dlg.errors,'差异预览无校验错误')
                    if name:
                        shot(name,dlg)
                    dlg.actor.setText('验收人员')
                    dlg.save.click()
                return handler

            modal(scope.save,'productStrategyPreview',save('12-配置差异预览'))
            wait(lambda:scope.ready and len(scope.saved)==2,'按门店保存两个策略')
            original_a = next(p for p in scope.saved.values() if p['sku']==a)
            shot('01-按门店管理生效策略')

            other = workspace.views.show_page(PRODUCT)
            other.set_scope(a)
            wait(lambda:other.ready and original_a['id'] in other.saved,'按商品读取相同台账和版本')
            other.board.group_list.setCurrentRow(2)
            wait(lambda:('QA02',a) in other.matching and ('QA03',a) in other.matching,'仅为当前商品查询未配置门店')
            edit(other,('QA02',a),36)
            edit(other,('QA03',a),48)
            other.reason.setText('按门店客群设不同库存目标')
            modal(other.save,'productStrategyPreview',save(None))
            wait(lambda:other.ready and len(other.saved)==3,'同商品按店分别维护 24、36、48')
            other.board.group_list.setCurrentRow(0)
            wait(lambda: original_a['id'] in other.in_filter,'按商品展示已配置门店')
            shot('02-按商品管理生效策略')
            edit(other, original_a['id'],12)
            modal(other.save,'productStrategyPreview',save(None))
            wait(lambda:other.ready and next(p['minimum'] for p in other.saved.values() if p['id']==original_a['id'])==12,
                 '长期下限以原策略 V002 取代24')
            check([p['minimum'] for p in repo.history(original_a['id'])]==[12,24],'原版本仍可追溯')

            other.board.focus(original_a['id'])
            other.board.model.checked.clear()
            other.reason.setText('短期活动库存保障')
            other.period.advanced.click()
            other.period.overlay.setChecked(True)
            end = (date.fromisoformat(day)+timedelta(days=2)).isoformat()
            other.period.end.setDate(QDate.fromString(end,'yyyy-MM-dd'))
            edit(other,original_a['id'],30)
            shot('05-高级生效设置临时覆盖')
            modal(other.save,'productStrategyPreview',save(None))
            wait(lambda:other.ready and len(other.saved)==4,'临时策略与长期策略并存')
            current = repo.list(('QA01',),sku=a)
            check(active_max(current,end)==30 and active_max(current,(date.fromisoformat(end)+timedelta(days=1)).isoformat())==12,
                  '失效日包含当日，次日恢复长期目标')
            all_view = workspace.views.show_page(ALL)
            wait(lambda:all_view.ready and len(all_view.visible)==5,'全部策略读取同一份版本台账')
            shot('03-全部策略与重叠检查')
            check(not win.results and not win.run_codes and not win.orders.head(day,'QA01'),'策略保存未启动计算或签发')
            report['passed'] = True
        except Exception:
            report['error'] = traceback.format_exc()
            shot('未通过-'+mode)
        finally:
            catalog_sync_ui.collect_scoped = original
            (root/(mode+'.json')).write_text(json.dumps(report,ensure_ascii=False,indent=2),'utf-8')
            win.job_dirty = False
            win._discard_close = True
            win.close()
            QTimer.singleShot(650,lambda:app.exit(0 if report['passed'] else 1))
    app.setQuitOnLastWindowClosed(False)
    QTimer.singleShot(330,exercise)
