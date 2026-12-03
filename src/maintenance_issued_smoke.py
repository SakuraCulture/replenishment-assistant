"""Windows acceptance through the workbench widgets with disposable local records."""
from contextlib import closing
import json
from pathlib import Path
import sys
import time
import traceback
from unittest.mock import patch

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QCheckBox, QMessageBox, QPushButton

from joint_export_smoke import isolated, press, wait, write


def state(path, job):
    import purchases
    import work_repository as wr
    with closing(wr.read_connection(path)) as db:
        events=list(db.execute('SELECT oid,warehouse,detail FROM lifecycle_events ORDER BY id'))
        parent=list(db.execute('SELECT oid,store,current FROM normal_orders ORDER BY store'))
    with closing(wr.read_connection(path.parent/'aoxiang/workflows.sqlite3')) as db:
        workflow=json.loads(db.execute('SELECT payload FROM ax_workflows WHERE id=?',(job,)).fetchone()[0])
    return dict(orders=parent, heads=[[row['oid'],row['warehouse'],row['number'],row['digest']]
                                    for row in purchases.targets(path)],
                events=events, tasks={i['key']:i['head'] for i in workflow['items']})


def protection(path, profile=None):
    from openpyxl import load_workbook
    import export_settings as settings
    import normal_exports as exports
    import order_identity
    profile = settings.DEFAULT_ISSUED_PROTECTION if profile is None else profile
    with closing(load_workbook(path)) as book:
        assert book.sheetnames==[*exports.SHEETS,order_identity.SHEET]
        assert bool(book.security.lockStructure) == bool(book.security.workbookPassword) == profile['lock_structure']
        assert book[order_identity.SHEET].sheet_state=='veryHidden'
        assert book.custom_doc_props['本月新品可编辑'].value == ('否' if profile['本月新品'] == settings.READ_ONLY else '是')
        assert book.custom_doc_props['签发输出格式'].value==exports.FORMAT_VERSION
        assert book.custom_doc_props['签发单保护'].value == exports.protection_property(profile)
        identities=order_identity.read(book)
        results={}
        for title in exports.SHEETS:
            ws=book[title]
            mode = profile[title]
            protected = mode != settings.UNPROTECTED
            assert ws.protection.sheet == bool(ws.protection.password) == protected, title
            if protected:
                assert not (ws.protection.autoFilter or ws.protection.sort or ws.protection.formatCells or
                            ws.protection.formatColumns or ws.protection.selectLockedCells), title
                assert ws.protection.insertRows and ws.protection.deleteRows, title
            assert ws['V1'].value==exports.MARK_HEADER
            codes={n:ws.cell(n,5).value for n in range(2,ws.max_row+1) if ws.cell(n,5).value}
            last=max(codes,default=1)
            assert ws.auto_filter.ref==f'A1:U{last}',(title,ws.auto_filter.ref)
            assert all(ws.cell(n,4).alignment.wrap_text for n in codes),title
            if codes:
                rule,=ws.conditional_formatting[f'A2:U{last}']
                assert rule.formula==['$V2<>""'],(title,rule.formula)
            if protected:
                for row in ws.iter_rows(min_row=1, max_row=ws.max_row+1, max_col=22):
                    for cell in row:
                        editable = cell.row in codes and (cell.column == 22 or
                                    cell.column == 17 and mode == settings.QUANTITY_ONLY)
                        assert cell.protection.locked != editable, (title,cell.coordinate)
            results[title]=[dict(sku=code,quantity=ws.cell(n,17).value) for n,code in codes.items()]
        return dict(identities=identities, business=results, structure_locked=profile['lock_structure'],
                    issued_protection=profile)



def deletion(app, win, root, case):
    import sqlite3
    from data_maintenance_ui import remove
    import purchases
    from ui_work_io import Progress
    from workbench_writer import transaction

    path=win.work_repository.path
    fixture=json.loads((root/'fixture.json').read_text('utf-8'))
    job=fixture['workflow']
    initial=state(path,job)
    win.browser_status.timer.stop()
    win.jst_fulfillment_runner.timer.stop()
    win.special_scheduler.stop()
    win.show_section(3)
    page=win.followup
    press(page,'全部未完成（不限日期）')
    wait(lambda:page.table.isEnabled() and len(page.records)==len(initial['heads']))
    press(page,'订单维护')
    all_heads=purchases.targets(path)
    chosen=next(h for h in all_heads if h['store']=='S1' and h['warehouse']=='河北仓')
    other=next(h for h in all_heads if h['store']=='S1' and h['warehouse']=='山东仓')
    clicks=[]
    events=[]
    failure=[]
    t0=time.perf_counter()
    locks=[]
    modal=None
    errors=[]
    armed=False

    if case=='incompatible-main':
        with transaction(path) as db:
            db.execute('UPDATE host_format SET version=77')
    if case=='incompatible-ax':
        from aoxiang_workflows import Workflows
        with Workflows(path.parent/'aoxiang').db(write=True) as db:
            db.execute('UPDATE ax_workflow_meta SET version=77')

    def tick():
        nonlocal modal,armed
        d=app.activeModalWidget()
        if not d:
            return
        try:
            title=d.windowTitle()
            if isinstance(d,Progress):
                if d.operation=='delete_orders' and case=='cancel' and locks and '等待其他操作' in d.note.text() and not armed:
                    armed=True
                    d.grab().save(str(root/'取消前等待写锁.png'))
                    d.reject()
                return
            if modal is d:
                return
            if title=='彻底删除订单及关联数据':
                modal=d
                events.append(('预检完成',time.perf_counter()-t0))
                d.grab().save(str(root/f'{len(clicks)+1}-删除预检.png'))
                confirm=next(b for b in d.findChildren(QPushButton) if b.text()=='永久删除上述订单')
                assert not confirm.isEnabled()
                if case=='cancel':
                    db=sqlite3.connect(path,timeout=.2)
                    db.execute('BEGIN IMMEDIATE')
                    locks.append(db)
                d.findChild(QCheckBox).setChecked(True)
                events.append(('确认正式删除',time.perf_counter()-t0))
                confirm.click()
            elif isinstance(d,QMessageBox):
                modal=d
                clicks.append(title)
                events.append((title,time.perf_counter()-t0))
                d.grab().save(str(root/f'{len(clicks)}-删除结果.png'))
                if title != '已彻底删除':
                    failure.append(d.text())
                d.accept()
        except Exception:
            errors.append(traceback.format_exc())
            d.reject()

    timer=QTimer(win);timer.setInterval(15);timer.timeout.connect(tick);timer.start()
    try:
        first=time.perf_counter()
        page.checked={(chosen['oid'],chosen['warehouse']):chosen}
        press(page,'彻底删除勾选订单')
        total=time.perf_counter()-first
        assert not errors,errors
        first_events=list(events)
        after=state(path,job)
        if case.startswith('incompatible'):
            assert not any(name=='预检完成' for name,_ in events)
            expected='超出本修复版支持' if case=='incompatible-main' else '翱象批次库写入格式不兼容'
            assert failure and expected in failure[0] and '未提交删除' in failure[0],failure
            assert after==initial
        elif case=='rollback':
            assert failure and 'QA_CACHE_ROLLBACK' in failure[0] and '未提交删除' in failure[0],failure
            assert after==initial
        elif case=='cancel':
            assert armed and after==initial and not failure,(events,failure)
        else:
            assert clicks==['已彻底删除'] and len(after['heads'])==len(initial['heads'])-1,(clicks,failure,after)
            assert after['orders']==initial['orders']
            assert after['heads']==[r for r in initial['heads'] if r[:2]!=[chosen['oid'],chosen['warehouse']]]
            assert after['events']==[r for r in initial['events'] if r[:2]!=(chosen['oid'],chosen['warehouse'])]
            assert after['tasks']=={k:v for k,v in initial['tasks'].items()
                                    if (v['oid'],v['warehouse'])!=(chosen['oid'],chosen['warehouse'])}
            # The same confirmation dialog also supports the legacy parent-only entry.
            modal=None
            parent=next(h for h in win.orders.headers() if h['oid']==other['oid'])
            remove(page,win,[parent])
            whole=state(path,job)
            assert clicks==['已彻底删除','已彻底删除'] and not errors,(clicks,failure,errors)
            assert len(whole['orders'])==1 and (whole['orders'][0][1])=='S2'
            assert whole['events']==[r for r in initial['events'] if r[0]!=chosen['oid']]
            assert all(v['store']=='S2' for v in whole['tasks'].values())
            assert whole['heads']==[r for r in initial['heads'] if r[0]!=chosen['oid']]
            write(root/'整店后状态.json',whole)
        with closing(sqlite3.connect(path.parent/'payment_matching/index-v1.sqlite3')) as db:
            rows=[r[0] for r in db.execute('SELECT k FROM views ORDER BY k')]
            expected=fixture['cache_keys']
            if case in ('protected','legacy'):
                expected=[key for key in expected if chosen['oid'] not in key]
            assert rows==expected,(rows,expected)
        write(root/'前后状态.json',dict(before=initial,after_one_warehouse=after))
        return dict(case=case,markers=first_events,all_markers=events,elapsed_first=total,messages=clicks,errors=failure)
    finally:
        timer.stop()
        for db in locks:
            db.rollback();db.close()



def pending_jst_deletion(app, win, root):
    """Replay the three parked receipt shapes with disposable signed warehouse orders."""
    from PySide6.QtWidgets import QTableView
    from data_maintenance_ui import remove
    from jst_auto_order_store import schema
    from purchases import targets
    from workbench_writer import transaction
    import jst_auto_order as service
    import work_repository as work

    path=win.work_repository.path
    fixture=json.loads((root/'fixture.json').read_text('utf-8'))
    replay=json.loads((root/'jst-pending-replay.json').read_text('utf-8'))
    initial=state(path,fixture['workflow'])
    heads=sorted(targets(path),key=lambda h:(h['store'],h['warehouse']))
    assert len(heads)==4 and len(replay)==3
    selected,spare=heads[:3],heads[3]
    by_online={item['online']:h for h,item in zip(selected,replay)}
    original_online=list(by_online)
    resolved=original_online[0]
    with transaction(path) as db:
        schema(db)
        for online,item in zip(original_online,replay):
            head=by_online[online]
            assert item['stage']=='IMPORT_UNKNOWN' and item['receipt']['success_count']==1
            db.execute('INSERT INTO jst_auto_orders(online,oid,warehouse,gid,stage,sequence,created,updated,'
                       'payload,digest,file_sha,workbook,proof,internal,platform_status,reason) '
                       'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (online,head['oid'],head['warehouse'],'isolated-replay','IMPORT_UNKNOWN',3,work.now(),work.now(),
                        work.dumps({'head':head}),head['digest'],'',b'',work.dumps({'import_receipt':item['receipt']}),
                        None,None,'已取得导入回执，等待核对原线上单号'))

    batches=[]
    def browser(path_arg,keys,owner,action,approved,progress,cancel):
        assert Path(path_arg)==path and action=='recover_delete'
        assert set(keys)<=set(by_online) and set(approved.values())=={3}
        batches.append(list(keys))
        response=[]
        for online in keys:
            if online==resolved:
                with transaction(path) as db:
                    db.execute("UPDATE jst_auto_orders SET stage='IMPORTED',internal='90001',sequence=4 WHERE online=?",(online,))
                response.append(dict(online=online,ok=True,internal='90001',check_reason='已核对唯一原单'))
            else:
                index=original_online.index(online)
                response.append(dict(online=online,ok=False,internal=None,check_code='CONTROL_NOT_READY' if index==1 else
                                     'ORIGINAL_NOT_FOUND',check_reason='浏览器控件待就绪' if index==1 else '未找到唯一原单'))
        return response

    page=win.followup
    win.show_section(3)
    press(page,'全部未完成（不限日期）')
    wait(lambda:page.table.isEnabled() and len(page.records)==4)
    press(page,'订单维护')
    page.checked={(head['oid'],head['warehouse']):head for head in selected}
    modes=[];errs=[];values=[]
    started=time.perf_counter()

    def tick():
        d=app.activeModalWidget()
        if not d:return
        try:
            title=d.windowTitle()
            if title=='删除预检 · 聚水潭原单核对' and title not in modes:
                modes.append(title)
                table=d.findChild(QTableView)
                model=table.model()
                values.extend([[model.index(i,j).data() for j in range(model.columnCount())]
                               for i in range(model.rowCount())])
                assert len(values)==3 and all(online in repr(values) for online in original_online)
                assert 'CONTROL_NOT_READY' in repr(values) and 'ORIGINAL_NOT_FOUND' in repr(values)
                assert '90001' in repr(values) and '导入成功 1 张' in repr(values)
                d.grab().save(str(root/'逐单原单核对.png'))
                press(d,'预检已勾选仓单')
            elif title=='彻底删除订单及关联数据' and title not in modes:
                modes.append(title)
                assert len(batches)==1
                assert state(path,fixture['workflow'])==initial
                d.grab().save(str(root/'缩选后再次确认.png'))
                d.findChild(QCheckBox).setChecked(True)
                press(d,'永久删除上述订单')
            elif isinstance(d,QMessageBox):
                modes.append(title)
                d.grab().save(str(root/'删除结果.png'))
                d.accept()
        except Exception:
            errs.append(traceback.format_exc())
            d.reject()

    timer=QTimer(win);timer.setInterval(20);timer.timeout.connect(tick);timer.start()
    try:
        with patch.object(service,'run_browser',side_effect=browser):
            press(page,'彻底删除勾选订单')
    finally:
        timer.stop()
    assert not errs and modes[-1]=='已彻底删除',(errs,modes)
    survive=state(path,fixture['workflow'])
    gone=by_online[resolved]
    identity=[gone['oid'],gone['warehouse']]
    assert survive['heads']==[h for h in initial['heads'] if h[:2]!=identity]
    assert survive['events']==[r for r in initial['events'] if list(r[:2])!=identity]
    assert survive['tasks']=={k:r for k,r in initial['tasks'].items() if [r['oid'],r['warehouse']]!=identity}
    with closing(work.read_connection(path)) as db:
        pending=list(db.execute('SELECT online,stage,sequence FROM jst_auto_orders ORDER BY online'))
    assert pending==[(key,'IMPORT_UNKNOWN',3) for key in sorted(set(original_online)-{resolved})]
    return dict(platform='local receipt replay; 0 live requests',recorded_receipts=original_online,lookup_batches=batches,
                modal_sequence=modes,selected_deleted=gone['number'],unselected_preserved=spare['number'],
                results=values,pending=pending,seconds=time.perf_counter()-started)

def issue(app, win, root):
    import export_settings as settings
    from export_locations import ExportSettingsDialog, config_path
    import work_repository as wr
    import normal_exports
    from export_files import sha256
    from purchases import targets

    payload=json.loads((root/'draft.json').read_text('utf-8'))
    win.restore_job({'day':payload['day'],'saved':'','payload':payload},owned=True)
    win.snapshot=lambda:json.loads((root/'draft.json').read_text('utf-8'))
    win.show_section(1);win.navigate(3)
    default = settings.DEFAULT_ISSUED_PROTECTION
    custom = {'lock_structure': False, '本月新品': settings.QUANTITY_ONLY,
              '往期新品': settings.UNPROTECTED, '中心仓动销补货清单': settings.READ_ONLY}

    def settings_dialog(expected, filename, selected=None):
        errors = []
        def check_dialog():
            box = app.activeModalWidget()
            try:
                assert isinstance(box, ExportSettingsDialog)
                current = {name: combo.currentData() for name, combo in box.issued_modes.items()}
                current['lock_structure'] = box.lock_structure.isChecked()
                assert current == expected, (current, expected)
                if selected is not None:
                    for name, combo in box.issued_modes.items():
                        combo.setCurrentIndex(combo.findData(selected[name]))
                    box.lock_structure.setChecked(selected['lock_structure'])
                assert box.grab().save(str(root/filename))
                if selected is None:
                    box.reject()
                else:
                    press(box, '保存设置')
            except Exception:
                errors.append(traceback.format_exc())
                if box:
                    box.reject()
        QTimer.singleShot(0, check_dialog)
        press(win, '导出设置')
        assert not errors, errors
        expected_saved = expected if selected is None else selected
        assert settings.load_preferences(config_path(win)).issued_protection == expected_saved

    settings_dialog(default, '签发单保护默认设置.png', default)
    roots=[root/'普通签发',root/'归档流式重导',root/'归档自定义保护']
    for folder in roots:folder.mkdir()
    active=None
    errors=[]
    stages=[]
    def tick():
        nonlocal active
        dialog=app.activeModalWidget()
        if dialog is None or active is dialog:
            return
        try:
            name=dialog.objectName()
            title=dialog.windowTitle()
            if name=='merchantSelection':
                active=dialog
                dialog.destination.setText(str(roots[0]))
                dialog.select_all(True)
                dialog.accept()
            elif name=='deliveryConfirm':
                active=dialog
                dialog.grab().save(str(root/'签发确认.png'))
                press(dialog,'确认签发并导出')
            elif title=='签发与导出结果':
                active=dialog
                dialog.grab().save(str(root/'签发与导出结果.png'))
                press(dialog,'继续本次补货')
            elif isinstance(dialog,QMessageBox):
                active=dialog
                if title=='导出签发单':
                    dialog.button(QMessageBox.StandardButton.Yes).click()
                else:
                    errors.append((title,dialog.text(),dialog.informativeText()))
                    dialog.accept()
            elif title=='签发单已导出':
                active=dialog
                dialog.grab().save(str(root/'归档重导结果.png'))
                dialog.accept()
        except Exception:
            errors.append(traceback.format_exc())
            dialog.reject()
    timer=QTimer(win);timer.setInterval(15);timer.timeout.connect(tick);timer.start()
    try:
        assert win.merchant_btn.isEnabled()
        win.merchant_btn.click()
        assert not errors,errors
        all_heads=targets(win.work_repository.path)
        h=next(h for h in all_heads if h['store']=='S1' and h['warehouse']=='河北仓')
        order=win.orders.get(wr.today(),h['store'])
        original=roots[0]/normal_exports.filename(order,h['warehouse'])
        normal_facts=protection(original)
        assert all(normal_facts['business'].values()),normal_facts
        original_hash=sha256(original)
        target=roots[1]/original.name
        # Replay an archived order through the usual historical export entry.
        # A deliberately tight budget selects the production streaming writer.
        class Tight:
            mode='ample'
            def export_fits(self, _):
                return False
            def description(self):
                return '隔离验收资源档'
            def refresh(self):
                pass
            def stats(self):
                return {}
        former=normal_exports._write_workbook
        def observe(*args,**kwargs):
            stages.append('流式' if args[-1] else '内存')
            return former(*args,**kwargs)
        with patch('export_locations.save_file',return_value=(str(target),'Excel')),patch.object(
                normal_exports,'Budget',Tight),patch.object(normal_exports,'_write_workbook',side_effect=observe):
            win.export_loaded_order({**order,'selected_warehouse':h['warehouse']})
            wait(target.is_file)
        assert stages==['流式'], stages
        assert protection(target)==normal_facts and sha256(original)==original_hash

        settings_dialog(default, '签发单自定义保护.png', custom)
        settings_dialog(custom, '签发单保护重新打开.png')
        alternate = roots[2]/original.name
        with patch('export_locations.save_file', return_value=(str(alternate),'Excel')):
            win.export_loaded_order({**order, 'selected_warehouse':h['warehouse']})
            wait(alternate.is_file)
            wait(lambda: win.worker is None)
        changed = protection(alternate, custom)
        assert changed['identities'] == normal_facts['identities']
        assert changed['business'] == normal_facts['business']
        assert sha256(original) == original_hash
        assert not errors,errors
        write(root/'WPS-输入依据.json',dict(head=h,input=str(original),sha256=original_hash,streamed=str(target),
                                           streamed_sha256=sha256(target),summary=normal_facts))
        return dict(normal=str(original), stream=str(target), custom=str(alternate), stages=stages,
                    workbook=normal_facts, custom_workbook=changed)
    finally:
        timer.stop()


def returned(app,win,root):
    import order_lifecycle
    from lifecycle_batch_ui import BatchImport,import_batch
    from export_files import sha256
    base=json.loads((root/'WPS-输入依据.json').read_text('utf-8'))
    edited=root/'WPS回传验收.xlsx'
    assert sha256(edited)!=base['sha256']
    updates=json.loads((root/'WPS-修改预期.json').read_text('utf-8'))
    before=base['summary']
    actual=protection(edited)
    assert actual['identities']==before['identities']
    for sheet, rows in before['business'].items():
        assert {r['sku']: r['quantity'] for r in actual['business'][sheet]} == {
            r['sku']: updates.get(r['sku'],r['quantity']) for r in rows}
    processing=set()
    errors=[]
    def tick():
        d=app.activeModalWidget()
        if isinstance(d,QMessageBox):
            errors.append((d.windowTitle(),d.text(),d.detailedText()))
            d.accept()
            return
        if not isinstance(d,BatchImport) or d.busy or not d.documents:
            return
        try:
            if d.issues:
                raise AssertionError(d.issues)
            if d.pages.currentIndex()==0 and 'review' not in processing:
                processing.add('review')
                d.grab().save(str(root/'WPS文件识别原仓单.png'))
                d.preview()
            elif d.review and d.pages.currentIndex()!=0 and 'saved' not in processing:
                processing.add('saved')
                d.grab().save(str(root/'WPS回传核对数量.png'))
                d.review.complete.setChecked(True)
                d.review.extra_ack.setChecked(True)
                d.review.save.click()
        except Exception:
            errors.append(traceback.format_exc())
            d.reject()
    timer=QTimer(win);timer.setInterval(20);timer.timeout.connect(tick);timer.start()
    try:
        receipt=import_batch(win,win,'return',[base['head']],[str(edited)])
        assert receipt and not errors,errors
        history=order_lifecycle.history(win.work_repository.path,base['head'],'return')
        assert len(history)==1
        rows=order_lifecycle.snapshot(win.work_repository.path,base['head'])['documents']['return']['payload']['rows']
        by_sku={r['sku']:r['base_quantity'] for r in rows}
        expected={r['sku']:str(updates.get(r['sku'],r['quantity']))
                  for items in before['business'].values() for r in items}
        assert len(rows)==len(expected) and by_sku==expected,(by_sku,expected)
        return dict(head=base['head']['number'],file=str(edited),sha256=sha256(edited),
                    row_count=len(rows),return_quantities=by_sku)
    finally:
        timer.stop()


def start_smoke(app,win,args):
    root,case=Path(args[0]).resolve(),args[1]
    isolated(win,root)
    def run():
        from version_info import diagnostic
        values=dict(case=case,passed=False,frozen=bool(getattr(sys,'frozen',False)),version=diagnostic())
        start=time.monotonic()
        try:
            if case=='issue':
                result=issue(app,win,root)
            elif case=='return':
                result=returned(app,win,root)
            elif case=='jst-pending':
                result=pending_jst_deletion(app,win,root)
            else:
                result=deletion(app,win,root,case)
            values.update(passed=True,actual=result)
        except Exception:
            values.update(error=traceback.format_exc())
        finally:
            values['seconds']=time.monotonic()-start
            write(root/(case+'-ui.json'),values)
            win.job_dirty=False;win._discard_close=True;win.close()
            QTimer.singleShot(1500,lambda:app.exit(0 if values['passed'] else 1))
    QTimer.singleShot(150,run)
