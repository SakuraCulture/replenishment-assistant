"""Visible Windows acceptance of small-window automatic order operations."""
from contextlib import closing
from decimal import Decimal
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtCore import QMimeData, QPoint, QRect, QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox, QTableView

import catalog_session_ui
from catalog_sync_client import ComponentError
from jst_auto_order_store import read
from jst_auto_order_ui import Orders
from jst_order_store import active
from jst_order_dialogs import JobDetails
from jst_results import key as scope_key
from jst_ui import GenerationDialog
from order_redo_smoke import Exercise, button
from platform_import_manual_fixture import JstManual
import work_repository as wr

LONG_REASON = (
    '聚水潭预览校验未通过。请核对原仓企业、平台店铺和原订单商品明细。\n'
    '第 1 项：原文件的商品编码与店铺有效商品尚未完成一一匹配。\n'
    '第 2 项：核对收货资料、销售计量单位和平台预览里的折合数量。\n'
    '第 3 项：本次查询回查到原线上单号，保留原任务供业务复核。\n'
    '第 4 项：请保留原文件及本次预览提示，逐项核查商品行后再继续。\n'
    '第 5 项：补充校验表的仓库范围、商品来源、数量、金额和参考批次。\n'
    '第 6 项：检查本次所选仓单的数量及商品状态，联系原作业负责人核对。\n'
    '完整原因结尾标记 ORD-LAYOUT-ENDING。'
)


class Portal(JstManual):
    interrupted_warehouse = None
    interrupted_batch = None
    original_stock_task = 'FIXTURE-ACCEPTED-STOCK'

    def acquire_wait(self,warehouses,cancel,progress):
        return self.acquire()

    def request(self, action, **args):
        if action=='sync.start' and args.get('allocation_preview'):
            warehouse=args['items'][0]['warehouse']
            if warehouse in self.no_stock_receipt:
                reply=super().request(action,**args)
                item=self.batches[reply['batch_id']]['items'][0]
                item['adoption_error']='合成采集失败，原始库存下载目录不可用'
                return reply
            if warehouse==self.interrupted_warehouse:
                if self.interrupted_batch:
                    self.calls.append(('sync.resume',(warehouse,)))
                    item=self.batches[self.interrupted_batch]['items'][0]
                    item.update(stage='WAIT_HOST',error=None)
                    return {'batch_id':self.interrupted_batch,'resumed':True,'native_task_ref':self.original_stock_task}
                reply=super().request(action,**args)
                self.interrupted_batch=reply['batch_id']
                item=self.batches[self.interrupted_batch]['items'][0]
                item.update(stage='ACCEPTED',native={'stage':'ACCEPTED','submissions':1,'nativeTaskRef':self.original_stock_task},
                            error={'message':'合成断线，原库存导出已受理'})
                return reply
        reply=super().request(action,**args)
        bid=args.get('batch_id')
        if action=='sync.provide_observation' and bid==self.interrupted_batch:
            self.batches[bid]['items'][0]['native']['nativeTaskRef']=self.original_stock_task
        return reply

    def order(self,action,spec,args):
        if action=='order.preview' and spec['online'] in self.layout_errors:
            raise ComponentError('PREVIEW_CHANGED',LONG_REASON)
        return super().order(action,spec,args)


def rect_values(rect):
    return [rect.x(),rect.y(),rect.width(),rect.height()]


def guard_stock_database(path, mode):
    """Reproduce the persisted writer contracts on the isolated fixture."""
    from catalog_sync import Adoptions
    from daily_order_rounds import schema
    from lifecycle_store import schema as document_schema

    Adoptions(path.parent,path,path.parent).ensure()
    with closing(sqlite3.connect(path)) as db,db:
        db.execute('CREATE TABLE IF NOT EXISTS source_files(sha TEXT PRIMARY KEY,name TEXT NOT NULL,saved TEXT NOT NULL,content BLOB NOT NULL)')
        db.execute('CREATE TABLE host_format(version INTEGER PRIMARY KEY,previous_backup TEXT NOT NULL)')
        db.execute("INSERT INTO host_format VALUES(1,'fixture')")
        guards=['host_writer_version']
        if mode=='daily':
            schema(db)
            document_schema(db)
            db.execute('CREATE TABLE daily_migration_keys(oid TEXT,warehouse TEXT,identity_digest TEXT,PRIMARY KEY(oid,warehouse))')
            db.execute('CREATE TABLE daily_cutover_changes(seq INTEGER PRIMARY KEY,kind TEXT,at TEXT)')
            guards.append('daily_writer_version')
        tables=[row[1] for row in db.execute('PRAGMA main.table_list') if row[2]=='table' and not row[1].startswith('sqlite_')]
        for table in tables:
            for verb in ('INSERT','UPDATE','DELETE'):
                for guard in guards:
                    db.execute(f'CREATE TRIGGER "{guard}_{table}_{verb}" BEFORE {verb} ON "{table}" '
                               f"BEGIN SELECT CASE WHEN {guard}()<>1 THEN RAISE(ABORT,'guarded write') END; END")
        if mode=='daily':
            db.execute("""CREATE TRIGGER daily_delta_jst_steps AFTER INSERT ON jst_steps
                          BEGIN INSERT INTO daily_cutover_changes(kind,at) VALUES('jst_steps',CURRENT_TIMESTAMP); END""")
    with closing(sqlite3.connect(path)) as db:
        try:
            db.execute("INSERT INTO source_files VALUES('unregistered','fixture','fixture',X'01')")
        except sqlite3.OperationalError as error:
            assert 'no such function' in str(error),str(error)
            if mode=='host':
                assert 'host_writer_version' in str(error),str(error)
            return {'writer_format':mode,'guard_count':len(tables)*len(guards)*3,'plain_writer_error':str(error)}
    raise AssertionError('fixture did not require a registered writer')


class LayoutExercise(Exercise):
    def __init__(self,app,win,root,fixture):
        self.app,self.win,self.root = app,win,root
        self.path = win.work_repository.path
        self.fixture = fixture
        self.phase = 'layout'
        self.portal = Portal(root/'platform')
        self.portal.layout_errors = set(fixture['errors'])
        self.shots = []

    def click(self,widget):
        assert widget.isVisible() and widget.isEnabled(), widget.text()
        QTest.mouseClick(widget,Qt.MouseButton.LeftButton)

    def small(self,dialog):
        dialog.resize(720,440)
        area=dialog.screen().availableGeometry()
        dialog.move(area.topLeft()+QPoint(30,42))
        QTest.qWait(70)
        assert (dialog.width(),dialog.height())==(720,440), rect_values(dialog.geometry())
        assert area.contains(dialog.frameGeometry()), (rect_values(area),rect_values(dialog.frameGeometry()))
        assert abs(dialog.devicePixelRatioF()-1.25)<0.001, dialog.devicePixelRatioF()

    def footer(self,dialog,controls):
        rects={}
        for control in controls:
            r=QRect(control.mapTo(dialog,QPoint()),control.size())
            assert control.isVisible() and dialog.rect().contains(r), (control.text(),rect_values(r))
            rects[control.text()]=rect_values(r)
        return rects

    def scroll(self,table,count):
        assert table.model().rowCount()==count and table.viewport().height()>=99
        rail=table.verticalScrollBar()
        assert (rail.maximum()>0)==(count>1), (count,rail.maximum())
        if count>1:
            table.scrollToBottom()
            index=table.model().index(count-1,0)
            assert rail.value()==rail.maximum() and table.visualRect(index).intersects(table.viewport().rect())
        return rail.maximum()

    def scroll_right(self,table):
        rail=table.horizontalScrollBar()
        assert rail.maximum()>0
        rail.setValue(rail.maximum())
        model=table.model()
        index=model.index(0,model.columnCount()-1)
        assert table.visualRect(index).right()<=table.viewport().width()
        assert table.visualRect(index).right()>0
        rail.setValue(0)
        return rail.maximum()

    def open_more(self,window):
        activated=[]
        problem=[]
        def verify():
            menu=window.more_menu
            try:
                assert menu.isVisible(), '更多操作菜单未打开'
                probe=window.buttons['probe']
                assert probe.isEnabled() and probe.text()=='核对平台账号和店铺'
                self.shot(menu,'更多操作菜单')
                QTest.mouseClick(menu,Qt.MouseButton.LeftButton,pos=menu.actionGeometry(probe).center())
                activated.append(True)
            except Exception as exc:
                problem.append(str(exc))
            finally:
                menu.close()
        QTimer.singleShot(80,verify)
        self.click(window.more_btn)
        self.wait(lambda:bool(activated or problem),'更多操作菜单')
        assert activated and not problem,problem
        assert any(a=='order.probe' for a,_,_ in self.portal.calls)

    def details(self,window,expected):
        detail={}
        def read_dialog(d):
            self.small(d)
            count=self.fixture['count']
            detail['scroll_max']=self.scroll(d.table,count)
            detail['buttons']=self.footer(d,(d.copy_btn,d.close_btn))
            if count>=60:
                self.shot(d,'作业明细_滚动到底')
            one=expected[2]
            term='ORD-LAYOUT-ENDING' if one in self.portal.layout_errors else one
            d.search.setText(term)
            QTest.qWait(60)
            assert d.model.rowCount()==1, d.model.rowCount()
            assert [d.model.data(d.model.index(0,i)) for i in range(3)]==list(expected[:3])
            assert d.reason.toPlainText()==expected[-1], repr(d.reason.toPlainText())
            if one in self.portal.layout_errors:
                bar=d.reason.verticalScrollBar()
                assert bar.maximum()>0
                bar.setValue(bar.maximum())
            saved=QMimeData()
            clipboard=self.app.clipboard()
            formats=clipboard.mimeData()
            if formats:
                for f in formats.formats():
                    saved.setData(f,formats.data(f))
            try:
                self.click(d.copy_btn)
                copied=clipboard.text()
                assert all(value in copied for value in (*expected[:3],expected[-1]))
            finally:
                clipboard.setMimeData(saved)
            detail.update(search=term,full_reason=expected[-1],searched_key=one,copied=True)
            self.shot(d,'查看与复制完整原因')
            self.click(d.close_btn)
        self.dialog(lambda:self.click(window.details_btn),JobDetails,read_dialog)
        return detail

    def submission_scope(self,window,expected,submit):
        """The checked list itself is the final authorization surface."""
        assert isinstance(self.portal,Portal)
        keys=[r['online'] for r in window.eligible(window.selected(),'submit')]
        assert keys == expected and keys
        control = window.buttons['submit']
        assert control.isEnabled() and not control.isDefault()
        self.shot(window,'确认导入勾选范围' if submit else '更改勾选前')
        if submit:
            self.click(control)
        else:
            rows = window.selected()
            window.select(False)
            assert not control.isEnabled()
            for n,r in enumerate(window.records):
                if r in rows:
                    window.table.item(n,0).setCheckState(Qt.CheckState.Checked)
        return {'keys':keys,'submitted':submit}

    def redo_batch(self,page,imported):
        def snapshot():
            with closing(wr.read_connection(self.path)) as db:
                tasks = {k:read(db,k) for k in imported}
                stock = {k:active(db,o['payload']['head']) for k,o in tasks.items()}
            return tasks, stock

        original, assigned = snapshot()
        ready = {next(k for k in imported if original[k]['payload']['head']['warehouse']==wh)
                 for wh in ('河北仓','山东仓')}
        pending, excluded = [k for k in imported if k not in ready][:2]
        selected = ready | {pending}
        for k in ready | {excluded}:
            self.portal.orders[k].update(native_status='已取消',status='review')
        first_call = len(self.portal.calls)

        def run_orders(w):
            self.small(w)
            for index,row in enumerate(w.records):
                w.table.item(index,0).setCheckState(Qt.CheckState.Checked if row['online'] in selected else Qt.CheckState.Unchecked)
            assert w.batch_redo_btn in w.more_menu.actions() and w.batch_redo_btn.isEnabled()
            assert w.redo_control.isEnabled()

            def confirm(accept):
                def review(d):
                    self.small(d)
                    model = d.findChild(QTableView).model()
                    assert {r[5] for r in model.rows}==selected
                    assert {r[5] for r in model.rows if r[2]=='可登记'}==ready
                    assert all(r[4]==original[r[5]]['internal'] for r in model.rows)
                    assert '尚未核实' in next(r[3] for r in model.rows if r[5]==pending)
                    cancel = button(d,'取消')
                    go = button(d,'确认登记 2 张')
                    assert cancel.isDefault()
                    self.footer(d,(cancel,go))
                    self.shot(d,'批量登记核对清单' if accept else '批量登记_取消前')
                    self.click(go if accept else cancel)
                self.dialog(lambda:self.click(w.redo_control),'批量登记重做 · 核对结果',review)

            confirm(False)
            tasks, stock = snapshot()
            assert stock==assigned and not any(tasks[k].get('historical') for k in ready)
            assert w.isVisible()

            def details(d):
                assert w.note.text()=='已登记 2 张 · 待处理 1 张'
                assert {r[2] for r in d.model.rows if r[3]=='已登记'}==ready
                assert {r[2] for r in d.model.rows if r[3]=='待处理'}=={pending}
                self.shot(d,'批量登记作业结果')
                self.click(d.close_btn)
            self.dialog(lambda:confirm(True),JobDetails,details)
        self.dialog(lambda:self.click(page.auto_tasks_btn),Orders,run_orders)

        expected = {scope_key(original[k]['payload']['head']) for k in ready}
        self.wait(lambda:not page.reading and {scope_key(r['head']) for r in page.records}==expected,'返回成功仓单')
        assert page.chosen==expected and {scope_key(h) for h in page.scope}==expected
        assert page.prepare_btn.isEnabled() and '已返回 2 张重做仓单' in page.status.text()
        self.shot(page,'两仓同时返回分配页')
        tasks, stock = snapshot()
        assert all(tasks[k]['historical'] and stock[k] is None and tasks[k]['stage']=='CANCELLED' for k in ready)
        assert all(tasks[k]==original[k] and stock[k]==assigned[k] for k in set(imported)-ready)
        lookups = self.portal.calls[first_call:]
        expected_lookups = {('order.lookup',original[k]['payload']['head']['warehouse'],k) for k in selected}
        assert len(lookups)==2*len(selected) and set(lookups)==expected_lookups,lookups
        return {'registered':sorted(ready),'pending':[pending],'unselected_cancelled':excluded,
                'cancel_before_confirm_left_allocations':True,'platform_requests':lookups,
                'returned_warehouses':sorted(h['warehouse'] for h in page.scope)}

    def fresh_stock(self,page,imported,redo):
        from jst_orders import lock

        page.clear_scope()
        self.wait(lambda:not page.reading and page.scope is None,'返回全部仓单')
        with closing(wr.read_connection(self.path)) as db:
            originals={k:read(db,k) for k in imported if k not in redo['registered']}
        wh_keys={wh:[k for k,o in originals.items() if o['payload']['head']['warehouse']==wh]
                 for wh in ('河北仓','山东仓')}
        picked=wh_keys['河北仓'][:2]+wh_keys['山东仓'][:1]
        other=wh_keys['河北仓'][2]
        selected={scope_key(originals[k]['payload']['head']) for k in picked}
        assert len(selected)==3
        lock(self.path,[originals[picked[0]]['gid']],'合成历史下单标记')
        writer_format=self.fixture.get('writer_format')
        fenced=guard_stock_database(self.path,writer_format) if writer_format else None
        page.chosen=selected
        page.render()
        page.controls()
        self.portal.stock={'河北仓':3,'山东仓':1}
        first_call=len(self.portal.calls)
        evidence={}

        def allocate(d):
            self.click(d.preview_btn)
            assert d.plan is not None,d.status.text()
            p=d.plan['payload']
            assert {scope_key(item['head']) for item in p['plans']}==selected
            assert p['reserved']=={'河北仓':{},'山东仓':{}}
            totals={wh:sum(Decimal(item['summary']['quantity']) for item in p['plans'] if item['head']['warehouse']==wh)
                    for wh in self.portal.stock}
            assert totals==self.portal.stock,totals
            evidence['quantities']={wh:str(q) for wh,q in totals.items()}
            self.shot(d,'重新分配_双仓最新库存预览')
            def confirm_allocation(confirm):
                assert confirm.findChild(QTableView).model().rowCount()==3
                self.click(button(confirm,'确认生成'))
            self.dialog(lambda:self.click(d.generate_btn),'确认本次库存分配',confirm_allocation)
            self.wait(lambda:d.receipt is not None and not d.worker,'保存本次分配')
            assert not d.receipt['errors'] and len(d.receipt['generated'])==3,d.receipt
            self.shot(d,'重新分配_本次已保存')
            self.click(button(d,'关闭'))
        self.dialog(lambda:self.click(page.reallocate_btn),GenerationDialog,allocate)
        self.wait(lambda:not page.reading and all(r['gid'] for r in page.records if scope_key(r['head']) in selected),'读取新分配')
        with closing(wr.read_connection(self.path)) as db:
            for k in picked:
                original=originals[k]
                head=original['payload']['head']
                gid=active(db,head)
                assert gid not in (None,original['gid'])
                stored=read(db,k)
                if writer_format=='daily':
                    assert stored['historical'] and {key:value for key,value in stored.items() if key!='historical'}==original
                    from daily_order_rounds import current
                    assert current(db,head,'allocation')['ref']==gid
                    assert db.execute("SELECT historical FROM warehouse_actions WHERE platform='jst' AND external_key=?",(k,)).fetchone()==(1,)
                else:
                    assert stored==original
            assert active(db,originals[other]['payload']['head'])==originals[other]['gid']
            if fenced:
                published=db.execute("""SELECT warehouse,source_sha FROM catalog_sync_applies
                                        WHERE purpose='default_catalog' AND state='APPLIED'""").fetchall()
                assert set(wh for wh,_ in published)=={'山东仓','河北仓'}
                from source_archive import read as original_archive
                assert all(original_archive(db,sha) for _,sha in published)
                fenced['adopted_and_archived']=sorted(wh for wh,_ in published)
                fenced['confirmed_allocations']=len(picked)
                fenced['original_history_preserved']=True
                if writer_format=='daily':
                    recorded=db.execute("SELECT count(*) FROM daily_cutover_changes WHERE kind='jst_steps'").fetchone()[0]
                    assert recorded==len(picked)
                    fenced['cutover_allocation_events']=recorded
                evidence['guarded_workbench']=fenced
        calls=self.portal.calls[first_call:]
        assert sorted(calls)==[('sync.start',('山东仓',)),('sync.start',('河北仓',))],calls
        return {**evidence,'selected':picked,'untouched_control':other,'platform_requests':calls,
                'original_orders_unchanged':True}

    def stock_recovery(self,page,imported,redo,fresh):
        omitted=set([*redo['registered'],*fresh['selected'],fresh['untouched_control']])
        with closing(wr.read_connection(self.path)) as db:
            values=[read(db,key) for key in imported if key not in omitted]
            heads={r['head']['warehouse']:r['head'] for r in (v['payload'] for v in values)}
            previous={wh:active(db,h) for wh,h in heads.items()}
        first='山东仓'; other='河北仓'
        assert set(heads)=={first,other}
        selected={scope_key(h) for h in heads.values()}
        self.portal.interrupted_warehouse=first
        page.chosen=selected
        page.render();page.controls()
        first_call=len(self.portal.calls)
        evidence={}

        def allocate(dialog,warehouse,partial):
            self.click(dialog.preview_btn)
            assert dialog.plan is not None,dialog.status.text()
            assert [p['head']['warehouse'] for p in dialog.plan['payload']['plans']]==[warehouse]
            assert dialog.generate_btn.isEnabled()
            if partial:
                assert first in dialog.status.text() and '待刷新' in dialog.status.text()
            evidence[warehouse]={'preview_text':dialog.status.text()}
            self.shot(dialog,'库存刷新_部分就绪' if partial else '库存刷新_沿原任务预览')
            def confirm_allocation(confirm):
                assert confirm.findChild(QTableView).model().rowCount()==1
                self.click(button(confirm,'确认生成'))
            self.dialog(lambda:self.click(dialog.generate_btn),'确认本次库存分配',confirm_allocation)
            self.wait(lambda:dialog.receipt is not None and not dialog.worker,'保存就绪仓')
            assert len(dialog.receipt['generated'])==1 and not dialog.receipt['errors'],dialog.receipt
            evidence[warehouse]['saved_text']=dialog.status.text()
            self.shot(dialog,'库存刷新_先保存就绪仓' if partial else '库存刷新_原任务恢复后保存')
            self.click(button(dialog,'关闭'))

        self.dialog(lambda:self.click(page.reallocate_btn),GenerationDialog,lambda d:allocate(d,other,True))
        self.wait(lambda:not page.reading,'从部分分配返回仓单列表')
        assert page.chosen=={scope_key(heads[first])},page.chosen
        with closing(wr.read_connection(self.path)) as db:
            assert active(db,heads[first])==previous[first]
            saved_other=active(db,heads[other]);assert saved_other and saved_other!=previous[other]
        self.dialog(lambda:self.click(page.reallocate_btn),GenerationDialog,lambda d:allocate(d,first,False))
        self.wait(lambda:not page.reading,'读取恢复后的分配')
        with closing(wr.read_connection(self.path)) as db:
            assert active(db,heads[other])==saved_other
            assert active(db,heads[first]) not in (None,previous[first])
        calls=self.portal.calls[first_call:]
        assert sorted(calls[:2])==[('sync.start',(first,)),('sync.start',(other,))],calls
        assert calls[2:]==[('sync.resume',(first,))],calls
        item=self.portal.batches[self.portal.interrupted_batch]['items'][0]
        assert item['native']['nativeTaskRef']==self.portal.original_stock_task and item['adoption']
        return {'warehouses':evidence,'platform_requests':calls,'original_task':item['native']['nativeTaskRef'],
                'orders':{wh:h['number'] for wh,h in heads.items()}}

    def stock_preview_feedback(self,page,imported,order_number):
        warehouse='山东仓'
        with closing(wr.read_connection(self.path)) as db:
            head=next(h for key in imported if (h:=read(db,key)['payload']['head'])['number']==order_number
                      and h['warehouse']==warehouse)
            original=active(db,head)
            assert original,(order_number,warehouse)
            receipt=wr.loads(db.execute("""SELECT payload FROM catalog_sync_applies
                                          WHERE warehouse=? AND state='APPLIED' AND purpose='default_catalog'
                                          ORDER BY rowid DESC LIMIT 1""",(warehouse,)).fetchone()[0])['ack']
        self.portal.interrupted_warehouse=None
        self.portal.no_stock_receipt.add(warehouse)
        page.chosen={scope_key(head)}
        page.render();page.controls()
        evidence={'order':order_number,'warehouse':warehouse}
        first_call=len(self.portal.calls)

        def check(dialog):
            def acknowledge(prompt):
                assert isinstance(prompt,QMessageBox)
                assert warehouse in prompt.text() and '原始库存下载目录不可用' in prompt.text(),prompt.text()
                assert button(prompt,'查看仓资料采集记录').isVisible()
                evidence['warning']=prompt.text()
                self.shot(prompt,'库存预览_失败原因弹窗')
                prompt.button(QMessageBox.StandardButton.Ok).click()
            self.dialog(lambda:self.click(dialog.preview_btn),'库存分配预览未完成',acknowledge)
            assert dialog.plan is None and not dialog.generate_btn.isEnabled()
            assert '原始库存下载目录不可用' in dialog.summary.text()
            self.shot(dialog,'库存预览_关闭提示后原因保留')
            self.portal.no_stock_receipt.remove(warehouse)
            with patch('catalog_sync_ui.open_sync',return_value=[receipt]) as records:
                self.click(dialog.stock_records_btn)
                self.wait(lambda:dialog.plan is not None and not dialog.previewing,'沿已采用的仓资料继续预览')
                records.assert_called_once_with(dialog.host,[warehouse],'default_catalog',dialog)
            assert dialog.generate_btn.isEnabled() and '本次预览 1 张仓单' in dialog.summary.text()
            evidence['preview_after_adoption']=dialog.summary.text()
            self.shot(dialog,'库存预览_原资料继续成功')
            self.click(button(dialog,'关闭'))

        self.dialog(lambda:self.click(page.reallocate_btn),GenerationDialog,check)
        evidence['platform_requests']=self.portal.calls[first_call:]
        assert evidence['platform_requests']==[('sync.start',(warehouse,))],evidence
        with closing(wr.read_connection(self.path)) as db:
            assert active(db,head)==original
        return evidence

    def run(self):
        count=self.fixture['count']
        keys=self.fixture['jst_keys']
        ready=self.fixture['ready']
        result={}
        def on_orders(w):
            self.small(w)
            result['window']={'logical_size':[w.width(),w.height()],
                              'screen':rect_values(w.screen().availableGeometry()),
                              'device_pixel_ratio':w.devicePixelRatioF()}
            footer=tuple(w.buttons[k] for k in ('preview','submit','recover'))+(w.close_btn,)
            before=self.footer(w,footer)
            initial_height=w.table.viewport().height()
            assert w.table.rowCount()==count
            self.click(button(w,'勾选当前列表'))
            assert [r['online'] for r in w.selected()]==keys
            if count==1:
                self.open_more(w)
            self.click(w.buttons['preview'])
            expected_previewed=count-len(self.portal.layout_errors)
            assert w.note.text()==f'已预览 {expected_previewed} 张 · 可确认导入 {len(ready)} 张 · {count-len(ready)} 张待处理',w.note.text()
            assert initial_height==w.table.viewport().height()
            assert len(w.job_rows)==count and not w.note.wordWrap()
            result.update(summary=w.note.text(),footer=before,table_height=initial_height,
                          order_horizontal_max=self.scroll_right(w.table),
                          order_scroll_max=self.scroll(w.table,count))
            assert self.footer(w,footer)==before
            self.shot(w,'主窗口_滚动到底')
            w.table.scrollToTop()
            self.shot(w,'主窗口_预览结果')
            if count==27:
                w.resize(1280,580)
                QTest.qWait(65)
                self.footer(w,footer)
                self.shot(w,'主窗口_常用尺寸')
                self.small(w)
            target=self.fixture['errors'][-1] if self.fixture['errors'] else next(
                (key for key in reversed(keys) if key not in ready),keys[0])
            detail=next(row for row in w.job_rows if row[2]==target)
            if self.portal.layout_errors:
                assert detail[-1].endswith(LONG_REASON)
                assert 'ORD-LAYOUT-ENDING' in detail[-1]
            elif count>1:
                assert '上次发送结果仍待核实' in detail[-1]
            result['details']=self.details(w,detail)
            excluded=None
            if count>=60:
                excluded=ready[0]
                row=next(i for i,r in enumerate(w.records) if r['online']==excluded)
                w.table.item(row,0).setCheckState(Qt.CheckState.Unchecked)
            eligible=[k for k in ready if k!=excluded]
            result['unselected_ready']=excluded
            result['selection_cleared']=self.submission_scope(w,eligible,False)
            assert not any(a=='order.import' for a,_,_ in self.portal.calls)
            result['confirmation_done']=self.submission_scope(w,eligible,True)
            imports=[key for a,_,key in self.portal.calls if a=='order.import']
            assert imports==eligible,(imports,eligible)
            result['imports']=imports
            assert self.footer(w,footer)==before
            self.click(w.buttons['recover'])
            assert [key for a,_,key in self.portal.calls if a=='order.import']==eligible
            assert '原单' in w.note.text()
            self.click(w.close_btn)

        def results_page(page):
            self.dialog(lambda:self.click(page.auto_tasks_btn),Orders,on_orders)
            if count==27:
                result['batch_redo']=self.redo_batch(page,result['imports'])
                result['fresh_stock']=self.fresh_stock(page,result['imports'],result['batch_redo'])
                result['stock_recovery']=self.stock_recovery(page,result['imports'],result['batch_redo'],result['fresh_stock'])
                result['stock_preview_feedback']=self.stock_preview_feedback(
                    page,result['imports'],result['stock_recovery']['orders']['山东仓'])
        with patch.object(catalog_session_ui,'manager',return_value=SimpleNamespace(session=self.portal)):
            self.enter('聚水潭导入单','jst',results_page)
        with closing(wr.read_connection(self.path)) as db:
            after={k:read(db,k) for k in keys}
            assert {k for k,r in after.items() if r['internal']}==set(result['imports'])
            assert all(after[k]['file_sha']==self.fixture['rows'][k]['file_sha'] for k in keys)
        result['count']=count
        result['screenshots']=self.shots
        result['calls']=self.portal.calls
        return result
