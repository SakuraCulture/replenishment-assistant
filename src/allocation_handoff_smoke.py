"""Isolated Windows UI handoff regression. Only warehouse responses are synthetic."""
from contextlib import closing
from decimal import Decimal
from pathlib import Path
import sqlite3
import sys
from threading import Event
import traceback
from types import SimpleNamespace

from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest


def install_visual_fixture(ui):
    """Leave every widget and decision to the operator. No live platform calls."""
    import catalog_sync_ui
    import jst_results_ui
    import warehouse_catalog
    assert ui.spec['synthetic'] and not ui.spec['live_platform']
    samples=warehouse_catalog.Repository(ui.path.parent).catalogs()
    ui.report.pop('passed')  # Only independent post-exit reconciliation can attest this run.
    ui.report.update(interactive=True,automation=False,warehouse_reads=[],handoffs=[])
    def stock(owner,folder,path,warehouses,purpose,resume,scope,progress,cancel,**kw):
        wh,=warehouses
        if (warehouses!=scope or not kw.get('allocation_preview') or purpose!='default_catalog'
                or Path(path).resolve()!=ui.path or wh not in samples):
            raise ValueError('此隔离环境只支持两仓分配预览')
        calls=ui.report['warehouse_reads']
        count=1+sum(c['warehouse']==wh for c in calls)
        job='sample-'+wh
        item=dict(account=dict(warehouse=wh),id=job)
        expected=dict(batch_id=job,item_ids=[job],unsubmitted=True) if wh=='山东仓' and count==2 else None
        calls.append(dict(warehouse=wh,attempt=count,resume=resume))
        if resume!=expected or count>(2 if wh=='山东仓' else 1):
            ui.log('非预期的额外取数',warehouse=wh)
            raise ValueError('出现重复取数，已阻断')
        if wh=='山东仓' and count==1:
            item.update(stage='QUEUED',failurePhase='WAIT_HOST',error=dict(code='HOST_TIMEOUT',message='尚未发出导出'))
            calls[-1].update(submissions=0,reason='HOST_TIMEOUT')
        else:
            data=samples[wh]
            item.update(stage='APPLIED',adoption=dict(warehouse=wh,purpose=purpose,apply_id=job,
                        revision=data['revision'],source_sha256=data['source_sha256']))
            calls[-1].update(submissions=1,reason='APPLIED')
        ui.log('本地模拟仓库存响应',warehouse=wh,item=item)
        return dict(batch=dict(id=job,purpose=purpose,items=[item]),stopped=False)
    def block(page,selected,preflight):
        ui.report['handoffs'].append([s['head']['number'] for s in selected])
        ui.log('库存分配已保存，停在平台准备之前',external_submissions=0)
    catalog_sync_ui.collect_scoped=stock
    jst_results_ui.ResultsPage.queue_platform=block
    ui.log('隔离样本已就绪，等待前台实际操作')


def exercise(ui):
    import catalog_sync_ui
    import jst_results_ui
    import jst_ui
    import warehouse_catalog
    import work_repository

    win, center = ui.win, ui.win.production_tasks
    samples = warehouse_catalog.Repository(ui.path.parent).catalogs()
    whs = {'河北仓', '山东仓'}
    calls, platform, caught = [], [], []
    entered, release = Event(), Event()
    original = {}
    ui.report['warehouse_reads'] = calls
    ui.report['preview_only_handoff'] = platform
    ui.report['ui_errors'] = caught
    assert ui.spec['synthetic'] and not ui.spec['live_platform'] and len(ui.spec['scope'])==4

    def collect(owner, folder, path, warehouses, purpose, resume, scope, progress, cancel, **kw):
        wh, = warehouses
        assert scope==[wh] and wh in whs and purpose=='default_catalog' and kw.get('allocation_preview')
        assert ui.path==Path(path).resolve()
        nth = 1 + sum(c['warehouse']==wh for c in calls)
        data = samples[wh]
        item = dict(account={'warehouse': wh}, id='fixture-item-'+wh)
        batch = dict(id='fixture-'+wh, purpose=purpose,items=[item])
        rec = dict(warehouse=wh,attempt=nth,request=resume or 'start',batch=batch['id'],
                   item=item['id'],queries=1,submissions=0,accepted=0)
        calls.append(rec)
        ui.report['simulated_reads'].append(wh)
        if ui.case=='dual_busy' and len(calls)==1:
            entered.set()
            assert release.wait(20),'takeover did not arrive'
        if ui.case=='dual_retry' and wh=='山东仓' and nth==1:
            item.update(stage='QUEUED',failurePhase='WAIT_HOST',
                        error=dict(code='HOST_TIMEOUT',message='主应用未提供查询前库存依据，未提交导出'))
            rec.update(error='HOST_TIMEOUT',queries=0)
        elif ui.case=='dual_unknown' and wh=='山东仓':
            assert nth==1 and not resume
            item.update(stage='SUBMISSION_UNKNOWN',native=dict(stage='SUBMITTING',submissions=1),
                        error=dict(code='SUBMISSION_UNKNOWN',message='原导出受理不明'))
            rec.update(error='SUBMISSION_UNKNOWN',submissions=1,accepted=None)
        else:
            if wh=='山东仓' and ui.case=='dual_retry':
                assert nth==2 and resume==dict(batch_id=batch['id'],item_ids=[item['id']],unsubmitted=True)
            else:
                assert nth==1 and resume is None,(wh,nth,resume)
            item.update(stage='APPLIED', adoption=dict(warehouse=wh,purpose=purpose,apply_id='sample-'+wh,
                        revision=data['revision'],source_sha256=data['source_sha256']))
            rec.update(submissions=1,accepted=1)
        return dict(batch=batch,stopped=False)

    def stop_before_platform(page, selected, preflight):
        platform.append([s['head']['number'] for s in selected])

    def save(stage):
        page = ui.goto(stage)
        ui.group(page,'all')
        page.select_page(False)
        page.warehouse_filter.setCurrentIndex(0)
        ui.settle()
        page.select_page(True)
        assert len(page.action_heads())==4
        dlg=ui.import_window(page)
        ui.preview_returns(dlg,'双仓回传.xlsx')
        ui.click(dlg.review.save)
        ui.until(lambda:not dlg.busy and not dlg.isVisible(),'仓单回执',15)
        ui.tick(350)
        ui.settle()
        ui.log('业务保存',stage=stage,scope=[[r['number'],r['version'],r['changed']] for r in dlg.receipt])
        assert len(dlg.receipt)==4 and all(r['changed'] for r in dlg.receipt)
        return page

    def takeover():
        page=ui.goto('jst')
        page.clear_selection()
        page.warehouse.setCurrentText('全部仓')
        ui.tick(170)
        for i in range(page.table.topLevelItemCount()):
            node=page.table.topLevelItem(i)
            node.setExpanded(True)
            page.table.setCurrentItem(node)
            QTest.keyClick(page.table,Qt.Key.Key_Space)
        ui.tick(140)
        assert len(page.effective_keys())==4
        ui.shot('02-分配列表勾选四张',win)
        ui.click(page.prepare_btn)
        ui.tick(140)
        visible=[v for v in center.views.values() if isinstance(v,jst_ui.GenerationDialog) and v.isVisible()]
        assert len(visible)==1 and visible[0] is original['view']
        ui.log('库存分配入口打开原窗口',in_progress=visible[0].previewing,requests=len(calls))
        ui.shot('03-手动接手',visible[0])
        if ui.case=='dual_busy':
            assert visible[0].previewing
            assert 1<=len(calls)<=2 and len({r['warehouse'] for r in calls})==len(calls)
            assert all(c['attempt']==1 and c['request']=='start' for c in calls)

    def poll():
        if not entered.is_set():
            return
        timer.stop()
        try:
            original['view']=center.views[next(iter(center.allocation_pending.values()))]
            takeover()
        except Exception:
            caught.append(traceback.format_exc())
        finally:
            release.set()

    catalog_sync_ui.collect_scoped=collect
    jst_results_ui.ResultsPage.queue_platform=stop_before_platform
    save('return')
    if ui.case=='dual_busy':
        timer=QTimer(win)
        timer.timeout.connect(poll)
        timer.start(75)
    op=save('operations')
    ui.until(lambda:bool(center.decisions) and len(calls)>=2,'双仓自动预览',18)
    key=next(iter(center.allocation_pending.values()))
    view=center.views[key]
    ui.until(lambda:not view.previewing,'预览结束',10)
    assert original.setdefault('view',view) is view and not caught,caught
    assert len(center.allocation_pending)==4
    assert op.layout_bridge.prepared_allocation()
    ui.shot('01-运营签发后原批次',win)
    ui.log('运营签发自动分配',caption=view.scope_hint.text(),reads=len(calls))
    if ui.case=='dual_takeover':
        takeover()
    elif ui.case!='dual_busy':
        ui.click(op.layout_bridge.next_scope)
        ui.tick(150)
    assert view.isVisible() and len([v for v in center.views.values() if isinstance(v,jst_ui.GenerationDialog)])==1
    assert len(calls)==(3 if ui.case=='dual_retry' else 2),calls
    rows=[dict(number=p['head']['number'],warehouse=p['head']['warehouse'],demand=p['rows'][0]['demand'],
               quantity=p['rows'][0]['quantity']) for p in view.plan['payload']['plans']]
    ui.log('接手后的预览',rows=rows,caption=view.scope_hint.text(),status=view.status.text())
    ui.shot('04-确认前分配范围',view)
    if ui.case=='dual_unknown':
        assert len(rows)==2 and all(r['warehouse']=='河北仓' for r in rows)
        assert '待核原导出' in view.status.text() and '未纳入 2 张' in view.scope_hint.text()
        assert not platform and not caught
        return
    assert len(rows)==4 and {r['number'] for r in rows}=={r['number'] for r in ui.spec['scope']}
    assert all([tuple(Decimal(r[k]) for k in ('demand','quantity')) for r in rows if r['warehouse']==wh]
               == [(8,8),(6,2)] for wh in whs),rows
    assert all(sum(c['submissions'] for c in calls if c['warehouse']==wh)==1 for wh in whs)
    if ui.case=='dual_takeover':
        from joined_filters_cases import select_cell
        from joined_filters_smoke import apply
        from joined_fields import column_key
        detail=view.review
        select_cell(detail.store_table,detail.store_model.index(1,0))
        ui.tick(150)
        assert detail.current['store']=='U' and '当前查看 2 / 2 行' in detail.detail_note.text()
        apply(detail.joined_detail.active,column_key('仓'),'in','山东仓')
        assert detail.model.rowCount()==1 and '当前查看 1 / 2 行' in detail.detail_note.text()
        assert detail.model.rows[detail.model.indices[0]][0]=='山东仓'
        assert '4 张' in view.scope_hint.text() and len(view.plan['payload']['plans'])==4
        ui.log('局部查货保持整批确认',scope=view.scope_hint.text(),caption=detail.detail_note.text())
        ui.shot('04b-门店明细只看山东确认仍为四张',view)
    if ui.case=='dual_strategy':
        from strategy_management import Management
        from scheduled_snapshots import Results
        win.results=Results({}, {}, {'T':{}})
        win.job_day=work_repository.today()
        win.input_dirty=False
        panel=Management(win)
        panel.entered()
        ui.until(lambda:panel.ready and not panel.manager.loading and not panel.manager.schedule_timer.isActive(),'等待真实目录和已有策略面板',22)
        ui.tick(200)
        before_refresh=panel.stock_loader.serial
        initial=panel.manager.data
        fresh=[]
        panel.manager.loaded.connect(lambda data:fresh.append(data))
        # Duplicate replies without a change to the named publication must not be reloaded.
        for wh in sorted(whs):
            catalog_sync_ui.Dialog.on_business_event(SimpleNamespace(host=win,adopted=[]),dict(kind='adopted',ack={'warehouse':wh},catalog=samples[wh]))
        ui.until(lambda:fresh or panel.manager.error,'核准原始目录信号',12)
        ui.tick(200)
        ui.log('相同目录仍使用原读取',same=initial is panel.manager.data,changed=panel.stock_loader.serial-before_refresh)
        assert fresh[-1] is initial and panel.stock_loader.serial==before_refresh
        # Reproduce a real publication with the existing synthetic contents so prices and allocation stay fixed.
        lib=warehouse_catalog.Repository(ui.path.parent)
        assert lib.folder.is_relative_to(ui.path.parent)
        for wh in sorted(whs):
            initial_sig=lib.published_identity(wh)
            lib.save(samples[wh],expected_digest=lib.current_digest(wh))
            assert initial_sig!=lib.published_identity(wh) and lib.catalogs()[wh]['revision']==samples[wh]['revision']
        ui.log('隔离目录按原内容重新发布，保留商品版本')
        state=[]
        panel.stock_loader.ready.connect(lambda reply,error:state.append(str(error) if error else 'OK'))
        previous=sys.excepthook
        sys.excepthook=lambda cls,err,tb:caught.append(''.join(traceback.format_exception(cls,err,tb)))
        try:
            form=SimpleNamespace(host=win,adopted=[])
            for wh in sorted(whs):
                catalog_sync_ui.Dialog.on_business_event(form,dict(kind='adopted',ack={'warehouse':wh},catalog=samples[wh]))
            ui.until(lambda:caught or state,'仓资料采用后刷新策略页',12)
            ui.tick(200)
            assert panel.stock_loader.serial>before_refresh
            ui.log('定时结果刷新',result_type=type(win.results).__name__,loaded=state,errors=caught,adopted=form.adopted)
            assert not win.input_dirty and isinstance(win.results,Results) and state and set(state)=={'OK'} and not caught,caught
            assert panel.ready and len(form.adopted)==2
        finally:
            sys.excepthook=previous
    if view.accept_issues.isVisible() and not view.accept_issues.isChecked():
        ui.click(view.accept_issues)
    assert view.generate_btn.isEnabled()
    QTest.mouseClick(view.generate_btn,Qt.MouseButton.LeftButton)
    assert not view.generate_btn.isEnabled()
    QTest.mouseClick(view.generate_btn,Qt.MouseButton.LeftButton)
    ui.until(lambda:bool(view.receipt) and view.worker is None,'双仓分配保存',16)
    ui.tick(350)
    assert not view.receipt['errors'] and len(view.receipt['generated'])==4
    assert not center.allocation_pending and len(platform)==1 and len(platform[0])==4,platform
    ui.shot('05-双仓保存后',win)
    with closing(sqlite3.connect(ui.path)) as db:
        lines=db.execute("""select a.warehouse,json_extract(g.payload,'$.head.number'),
             json_extract(g.payload,'$.rows[0].demand'),json_extract(g.payload,'$.rows[0].quantity'),r.quantity,a.gid
             from jst_active a join jst_generations g on g.gid=a.gid
             join jst_reservations r on r.gid=a.gid order by a.warehouse,2""").fetchall()
        counts={t:db.execute('select count(*) from '+t).fetchone()[0] for t in ('jst_active','jst_generations','jst_reservations')}
    ui.log('连续确认后核对有效分配和预留',lines=lines,counts=counts,steps_to_platform=platform)
    assert set(counts.values())=={4} and len(lines)==4 and len({l[5] for l in lines})==4
    assert sorted(platform[0])==sorted(r['number'] for r in rows)
    assert {l[1]:(Decimal(l[2]),Decimal(l[3]),Decimal(l[4])) for l in lines}=={
        r['number']:(Decimal(r['demand']),Decimal(r['quantity']),Decimal(r['quantity'])) for r in rows}
