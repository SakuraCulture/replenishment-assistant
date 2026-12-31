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


def stores(win, total=3, *, prefixes=()):
    from aoxiang_directory import atomic_json, directory_version
    from store_profiles import Repository, prepare
    rows = [{'code':code,'name':name,'source_rows':[i]} for i,(code,name) in enumerate(
        [('QA01','义堂店（验收）'),('QA02','琅琊古城店（验收）'),('QA03','五莲店（验收）')]+[(f'QA{i:02d}',f'第{i}店（验收）') for i in range(4,total+1)],2)]
    for row,prefix in zip(rows,prefixes):
        row['name']=prefix+row['name']
    target = win.work_repository.path.parent/'aoxiang/store-directory.json'
    atomic_json(target,{'schema':1,'items':rows,'version':directory_version(rows)})
    repo = Repository(win.work_repository.path)
    repo.commit(repo.initialize_plan(),'验收人员')
    repo.commit(prepare(repo.snapshot(),[
        {'code':x['code'],'values':{'province':'山东省','city':'临沂市' if i<2 else '日照市',
                                   'district':'验收区','store_type':'标准店' if i!=2 else 'MINI','status':'营业中'}}
        for i,x in enumerate(rows)]),'验收人员')


def example(wh, day, total=225):
    is_hb = wh == WAREHOUSES[0]
    items = {}
    for i in range(1,total+1):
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
            from PySide6.QtCore import QEventLoop
            loop=QEventLoop()
            QTimer.singleShot(18,loop.quit)
            loop.exec()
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
                    dialog.done(0)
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

    def exercise():
        app.setAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs,True)
        import catalog_sync_ui
        from catalog_sync import SyncProgress
        from product_catalog import Query
        from product_catalog_filters import Tags
        source = image_mode(root)
        original = catalog_sync_ui.collect_scoped
        repo = Repository(win.work_repository.path)
        day = win.job_day
        recorder = None
        try:
            app.setQuitOnLastWindowClosed(False)
            if mode in ('packv2','box','ownership','festival','routes','links','legacybox','triplet','life','lifegroup','lifebatch','lifeexcel','lifescale','lifedraft','lifedate','liferestart','lifepatch'):
                from strategy_box_smoke import start
                start(win,repo,day,root,modal,check,wait,shot,report,mode)
                report['passed']=True
                return
            if mode.startswith('scoped') and mode.isalnum():
                from strategy_scoped_smoke import exercise as scoped_exercise
                scoped_exercise(app,win,root,mode[6:],report,modal,check,wait,shot)
                report['passed']=True
                return
            if mode.startswith('profile') and mode.isalnum():
                from store_association_smoke import exercise as profiles
                profiles(app,win,root,mode[7:],report,modal,wait,shot)
                report['passed']=True
                return
            if mode.startswith('import') and mode.isalnum():
                from strategy_import_smoke import exercise_import
                exercise_import(app,win,root,mode[6:],report,modal,wait,shot)
                report['passed']=True
                return
            if '--record-steps' in args[2:]:
                if mode not in ('impactresume','impactseededpause','impactedit','impactseedededit'):
                    raise ValueError('此场景未声明录制范围')
                from confirmation_race_smoke import Recording
                from types import SimpleNamespace
                recorder=Recording(SimpleNamespace(phase=mode,root=root,win=win,app=app))
                recorder.timer.setInterval(750)
                report['recording']=str(recorder.folder.name)
            if mode in ('reviewblank','reviewlimits','reviewviews','reviewrunning',
                         'reviewlate','reviewfuture','reviewhistory','reviewexpired'):
                from strategy_review_smoke import start
                start(win,repo,day,root,modal,check,wait,shot,report,mode)
                report['passed']=True
                return
            if mode.startswith('impact'):
                if mode in ('impactsources','impactfetch','impactfetchresume'):
                    from strategy_sources_smoke import start
                elif mode=='impactdependencies':
                    from strategy_dependency_smoke import start
                elif mode in ('impactisolate','impactpressure'):
                    from strategy_admission_smoke import start
                else:
                    from strategy_impact_smoke import start
                start(win,repo,day,root,modal,check,wait,shot,report,mode)
                report['passed']=True
                return
            if mode in ('cycle','pilot','paging'):
                from strategy_cycle_smoke import start
                start(win,repo,day,root,modal,check,wait,shot,report,mode)
                report['passed']=True
                return
            if mode in ('boundary','reopen','crash','recovery','guardrails','switch','legacy','lazy'):
                from strategy_cycle_smoke import boundaries
                boundaries(win,repo,day,root,modal,check,wait,shot,report,mode)
                report['passed']=True
                return
            stores(win,180 if mode.startswith("scale") else 3)
            win.showMaximized()
            report['dpi'] = win.devicePixelRatioF()
            if not source:
                for wh in WAREHOUSES:
                    value = example(wh,day,501 if mode.startswith("scale") else 225)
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
                after = example(WAREHOUSES[0],day,501 if mode.startswith("scale") else 225)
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
            from strategy_acceptance import exercise_v2
            exercise_v2(win,workspace,repo,day,root,modal,check,wait,shot,report,(a,b,c),mode)
            report['passed'] = True
        except Exception:
            report['error'] = traceback.format_exc()
            shot('未通过-'+mode)
        finally:
            catalog_sync_ui.collect_scoped = original
            if recorder:
                recorder.finish()
            (root/(mode+'.json')).write_text(json.dumps(report,ensure_ascii=False,indent=2),'utf-8')
            win.job_dirty = False
            win._discard_close = True
            win.close()
            QTimer.singleShot(650,lambda:app.exit(0 if report['passed'] else 1))
    app.setQuitOnLastWindowClosed(False)
    QTimer.singleShot(330,exercise)
