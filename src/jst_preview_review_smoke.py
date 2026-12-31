"""Windows acceptance for the isolated review fixture; imported only by jst_one_click_smoke."""
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sys
import time
import traceback
from types import SimpleNamespace

from PySide6.QtCore import Qt,QTimer,QPoint
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QCheckBox,QMessageBox,QPushButton,QTableView,QToolButton

from jst_one_click_fixture import Component
from catalog_sync_client import ComponentError
import work_repository as wr

SD,HB = '山东仓','河北仓'
CAO = 'CXTCXQA18'
C, D = (CAO,SD), (CAO,HB)
A, B = ('N',HB), ('N',SD)
T, U = ('T',SD), ('T',HB)
Z = ('Z',SD)
PLAN = {
    'store_address': ([C, D], [C]),
    'store_conflict': ([C, D], []),
    'company_scope':([T,U,D,Z],[]),
    'company_wrong':([T,U],[]),
    'company_shop':([T,U],[]),
    'company_repeat':([T,U,D,Z],[]),
    'company_check':([T,U,D,Z],[]),
    'company_go':([T,U],[T,U]),
    'company_resume':([D],[D]),
    'company_recheck':([T,U,D],[]),
    'company_lookup':([T,U,D],[]),
    'company_unknown':([U],[U]),
    'company_recover':([U],[]),
    'first':([C],[]),
    'continue':([C],[C]),
    'lookup':([C],[]),
    'mixed':([C,D,A,B,T,U,Z],[C,A]),
    'remaining':([D,B],[D,B]),
    'verify':([C,D,A,B,T,U],[]),
    'failed':([B,T,U],[]),
    'repair':([B],[B]),
    'unknown':([D],[D]),
    'original':([D],[]),
    'fill':([Z],[Z]),
    'edit':([C],[C]),
    'other':([C],[]),
    'other_confirm':([C],[C]),
}


def exercise(app,win,out,phase,spec):
    import catalog_session_ui
    from version_info import diagnostic
    from jst_one_click_ui import PreviewReview
    from jst_auto_order_ui import Profiles, Orders

    if phase not in PLAN or {v['store'] for v in spec['orders']}!={CAO,'N','T','Z'}:
        raise ValueError('验收样本范围不符')
    wanted, confirm = PLAN[phase]
    target = {(v['store'],v['warehouse']): v['number'] for v in spec['orders']}
    ids = {v:k for k,v in target.items()}
    path = win.work_repository.path
    if (out/('simulation-'+phase+'.json')).exists():
        raise ValueError('请从独立原样本副本开始')

    class Platform(Component):
        # Reserve this simulated browser for the foreground, including the restart
        # after a dropped reply. The user-initiated read must claim that result.
        scheduled_waiting = True

        def order(self, action, request, args):
            if (phase=='failed' and action=='order.preview' and request['shop']=='N · 山东仓新店铺'):
                raise ComponentError('PREVIEW_CHANGED','模拟单店平台预览未通过')
            result=super().order(action,request,args)
            if phase=='company_shop' and action=='order.probe' and request['warehouse']==HB:
                result['binding']['shop_id']='999'
            return result

    port = Platform(out/'fixture-component')
    port.stock = spec['stock']
    only_check=phase in ('company_check','company_scope','company_wrong','company_shop','company_repeat','company_recheck')
    if phase.startswith('company_'):
        port.accounts[0].update(expectedUid='88',bindingVersion=9)
        port.accounts[1].update(bindingVersion=8)
        if phase in ('company_recover','company_lookup','company_recheck'):
            port.accounts[0].update(expectedUid='97',bindingVersion=11)
        if phase=='company_wrong':
            port.accounts[0].update(expectedCoid='999')
    port.drop_import_response = phase in ('unknown','company_unknown')
    history = out/'fixture-platform.json'
    if history.exists():
        port.orders = json.loads(history.read_text('utf-8'))
    previous = len(port.orders)
    started = time.monotonic()
    clicks, dialogs, checks, images = [], [], [], []
    report = dict(synthetic=True,live_platform=False,build=diagnostic(),frozen_exe=bool(getattr(sys,'frozen',False)),
                  phase=phase,passed=False,expected=[target[k] for k in wanted],manual=[target[k] for k in confirm],
                  before=previous,calls=port.calls,clicks=clicks,dialogs=dialogs,checks=checks,images=images)
    errors = []
    def save(widget,tag):
        file = f'{phase}-{len(images)+1:02d}-{tag}.png'
        assert widget.grab().save(str(out/file))
        images.append(file)

    def wait(fn):
        for _ in range(800):
            if errors:
                raise RuntimeError(errors[0])
            if fn():
                return
            QTest.qWait(25)
        raise TimeoutError(str((phase,clicks[-3:])))

    def click(widget,caption,point=None):
        assert widget.isVisible() and widget.isEnabled(),caption
        point = point or widget.rect().center()
        if isinstance(widget,QCheckBox):
            point = QPoint(9,widget.height()//2)
        assert widget.rect().contains(point),(caption,point,widget.rect())
        hit = widget if widget.isWindow() else widget.window().childAt(widget.mapTo(widget.window(),point))
        assert hit is widget or widget.isAncestorOf(hit),(caption,str(hit))
        clicks.append([caption,round(time.monotonic()-started,3)])
        QTest.mouseClick(widget,Qt.MouseButton.LeftButton,Qt.KeyboardModifier.NoModifier,point)

    def press(parent,caption):
        control = next(b for b in parent.findChildren(QPushButton)
                       if b.isVisible() and caption in (b.text(),b.accessibleName()))
        click(control,caption)

    def trigger(page,menu_name,name):
        menu_btn = next(b for b in page.findChildren(QToolButton) if b.isVisible() and b.text()==menu_name)
        menu = menu_btn.menu()
        def choose():
            try:
                action = next(a for a in menu.actions() if a.text()==name)
                assert action.isEnabled(),name
                click(menu,name,menu.actionGeometry(action).center())
            except BaseException:
                errors.append(traceback.format_exc())
                menu.hide()
        QTimer.singleShot(160,choose)
        click(menu_btn,menu_name)

    def current_tasks():
        with closing(wr.read_connection(path)) as db:
            return [dict(number=n,gid=g,online=k,sequence=s,stage=t,file_sha=f,internal=i)
                    for n,g,k,s,t,f,i in db.execute("""SELECT json_extract(payload,'$.head.number'),gid,online,
                         sequence,stage,file_sha,internal FROM jst_auto_orders ORDER BY online""") if n in ids]

    cancel_scope = phase=='first'
    filled = False
    inspected = False
    def review(dialog):
        nonlocal inspected
        save(dialog,'核对平台预览')
        rows = dialog.rows
        expected = set(wanted)-{T,U,Z} if phase=='mixed' else set(wanted)
        if phase=='store_address':
            expected={C}
        assert {ids[r['head']['number']] for r in rows}==expected,expected
        assert not dialog.checked and not dialog.submit.isEnabled()
        initial = current_tasks()
        states = {ids[r['number']]:r['stage'] for r in initial}
        assert all(states[k]=='PREVIEWED' for k in expected)
        assert not any(r['online'] in port.orders for r in rows)
        if phase=='mixed':
            assert all(states[k]=='IMPORTED' for k in (T,U)) and Z not in states
            checks.append('待核窗口出现前，两张常规单均已回绑，四张仅预览，缺址单未生成')
        if phase in ('continue','remaining','other','other_confirm'):
            assert not port.calls,port.calls
            checks.append('重启沿用原预览，人工核对前无平台动作')
        details=[]
        for i,row in enumerate(rows):
            key = ids[row['head']['number']]
            item = dialog.list.item(i)
            dialog.list.scrollToItem(item)
            click(dialog.list.viewport(),target[key],dialog.list.visualItemRect(item).center())
            assert dialog.list.currentRow()==i
            text=dialog.details.toPlainText()
            r=row['review']
            assert all(str(x) in text for x in (target[key],key[1],r['contact']['address'],r['contact']['buyer'],
                     r['contact']['recipient'],r['contact']['phone'],r['binding']['shop'],row['online'],
                     r['stats']['quantity']+' 件',f"¥{float(r['amount']):,.2f}")),text
            details.append(text)
            if key==A:
                assert '合成新路99号' in text
            if key==B:
                assert '山东仓新店铺' in text
            if phase=='first' and not inspected:
                inspected=True
                press(dialog,'查看本单商品')
                click(dialog.verify,'勾选核对')
                assert dialog.submit.isEnabled()
                click(dialog.verify,'取消勾选')
                assert not dialog.submit.isEnabled()
            if key in confirm:
                click(dialog.verify,'已核对 '+target[key])
                assert row['online'] in dialog.checked
        assert dialog.checked=={r['online'] for r in rows if ids[r['head']['number']] in confirm}
        report.update(before_confirmation=initial,details=details,pre_confirm_calls=list(port.calls))
        save(dialog,'本次人工范围')
        checks.append('逐仓单核对店铺、收货人、地址、线上号和数量金额，默认未授权')
        if confirm:
            click(dialog.submit,dialog.submit.text())
        else:
            press(dialog,'稍后核对')

    seen = []
    def inspect_review(dialog):
        try:
            review(dialog)
        except BaseException:
            errors.append(traceback.format_exc())
            dialog.reject()

    def tick():
        nonlocal cancel_scope,filled
        dialog = app.activeModalWidget()
        if not dialog or not dialog.isVisible() or dialog in seen:
            return
        title = dialog.windowTitle()
        try:
            if errors:
                dialog.reject()
                return
            if isinstance(dialog,QMessageBox):
                raise AssertionError((dialog.text(),dialog.detailedText()))
            if title=='按仓批量重新核验':
                from PySide6.QtWidgets import QComboBox
                seen.append(dialog)
                if phase=='company_scope':
                    field=dialog.findChild(QComboBox)
                    for _ in range(field.findData(HB)):
                        QTest.keyClick(field,Qt.Key.Key_Down)
                    assert field.currentData()==HB
                save(dialog,'核验范围')
                press(dialog,'开始核验（不下单）')
            elif title=='按仓核验结果':
                seen.append(dialog)
                rows=dialog.findChild(QTableView).model().rows
                report['results']=rows
                save(dialog,'逐单结果')
                actual={ids[row[2]]:row[3] for row in rows}
                wanted_result={T:'已通过',U:'已通过',D:'待确认',Z:'待核'}
                if phase=='company_recheck':
                    wanted_result=dict.fromkeys(wanted,'仅核原单')
                elif phase=='company_scope':
                    wanted_result={U:'已通过',D:'待确认'}
                elif phase in ('company_wrong','company_shop'):
                    wanted_result={T:'已通过',U:'待处理'}
                assert actual==wanted_result,rows
                press(dialog,'仅勾选本次通过项' if phase=='company_check' else '保留原勾选并关闭')
            elif isinstance(dialog,PreviewReview):
                seen.append(dialog)
                dialogs.append(dict(title=title))
                # Product details opens a nested modal; keep the observer timer free.
                QTimer.singleShot(0,lambda:inspect_review(dialog))
            elif isinstance(dialog,Profiles):
                seen.append(dialog)
                key = Z if phase=='fill' else C
                assert dialog.key()==key,dialog.key()
                field=dialog.fields['address']
                field.selectAll()
                QTest.keyClicks(field,'QA-NEW-123')
                press(dialog,'保存本仓收货资料')
                assert '已保存' in dialog.status.text()
                save(dialog,'修改本仓资料')
                press(dialog,'关闭')
                filled=True
            elif title in ('所选仓单待核','确认一键分配下单','一键作业结果','原分配商品明细'):
                seen.append(dialog)
                rows = dialog.findChild(QTableView).model().rows
                dialogs.append(dict(title=title,rows=rows))
                save(dialog,title)
                if title=='原分配商品明细':
                    assert rows==[('0002','4','2','8')],rows
                    press(dialog,'关闭')
                    return
                assert {r[2] for r in rows}=={target[k] for k in wanted},rows
                assert len(rows)==len(wanted)
                if title=='所选仓单待核':
                    if phase=='store_conflict':
                        assert all('门店身份' in r[-1] for r in rows),rows
                        report['results']=rows
                        press(dialog,'关闭')
                        return
                    assert phase=='fill' and not filled and '地址' in rows[0][-1]
                    press(dialog,'补齐所选仓单资料')
                elif title=='确认一键分配下单':
                    if phase=='store_address':
                        actions={ids[r[2]]:r[-1] for r in rows}
                        assert '预览' in actions[C] and '地址' in actions[D],rows
                    if cancel_scope:
                        cancel_scope=False
                        press(dialog,'取消')
                    else:
                        press(dialog,'确认本次作业')
                else:
                    report['results'] = rows
                    press(dialog,'关闭')
        except BaseException:
            errors.append(traceback.format_exc())
            if dialog.isVisible():
                dialog.reject()

    def run():
        original = catalog_session_ui.manager
        catalog_session_ui.manager=lambda _:SimpleNamespace(session=port)
        timer=QTimer(win)
        timer.timeout.connect(tick)
        timer.start(70)
        try:
            win.showMaximized()
            QTest.qWait(240)
            press(win,'订单跟踪')
            wait(lambda:hasattr(win,'fulfillment') and win.fulfillment.nav['jst'].isVisible())
            click(win.fulfillment.nav['jst'],'库存分配')
            page=win.fulfillment.current
            wait(lambda:page.data and not page.reading)
            if len(page.visible_records())!=8:
                trigger(page,page.desk_layout.dates.text(),'今日订单')
            wait(lambda:not page.reading and len(page.visible_records())==8)
            table=page.table
            for i in range(table.topLevelItemCount()):
                group=table.topLevelItem(i)
                for j in range(group.childCount()):
                    item=group.child(j)
                    if any(target[k] in item.text(0) for k in wanted):
                        assert group.isExpanded()
                        table.scrollToItem(item)
                        rect=table.visualItemRect(item)
                        click(table.viewport(),item.text(0),QPoint(rect.left()+9,rect.center().y()))
                        assert item.checkState(0)==Qt.CheckState.Checked
            assert len(page.chosen)==len(wanted),(page.chosen,wanted)
            save(win,'勾选范围')
            report['before_tasks']=current_tasks()
            if phase=='edit':
                trigger(page,'环节工具','买家和收货资料')
                wait(lambda:filled and not page.reading)
            if phase=='first':
                trigger(page,'订单生成',page.one_click_btn.text())
                wait(lambda:not cancel_scope and not page.reviewing and not page.reading)
                assert not port.calls and not current_tasks()
                checks.append('首次取消整批未拉库存、未分配、未预览、未下单')
            if only_check:
                trigger(page,'订单生成',page.company_btn.text())
                wait(lambda:not page.reviewing and report.get('results'))
                assert len(page.chosen)==(2 if phase=='company_check' else len(wanted))
            elif phase in ('other','other_confirm'):
                trigger(page,'订单生成',page.auto_tasks_btn.text())
                def orders_window():
                    return next((d for d in app.topLevelWidgets() if isinstance(d,Orders) and d.isVisible()),None)
                wait(orders_window)
                tasks = orders_window()
                wait(lambda:not tasks.busy and len(tasks.records)==1)
                assert tasks.records[0]['one_click_review']
                press(tasks,'勾选当前列表')
                save(tasks,'自动下单任务')
                press(tasks,'确认提交平台订单')
                wait(lambda:not tasks.busy and 'pre_confirm_calls' in report)
                assert tasks.records[0]['stage']==('IMPORTED' if confirm else 'PREVIEWED')
                save(tasks,'原任务结果')
                checks.append('自动下单任务也须逐单确认，不会沿用列表勾选放行')
                press(tasks,'关闭')
            else:
                trigger(page,'订单生成',page.one_click_btn.text())
                wait(lambda:not page.reviewing and not page.reading and report.get('results'))
            assert not errors,errors
            QTest.qWait(250)
            save(win,'回到工作台')
            report['after_tasks']=current_tasks()
            report['selection_after'] = sorted(page.chosen)
            report['pending_in_list']=[r['head']['number'] for r in page.records if r.get('one_click_pending')]
            calls=Counter(c[0] for c in port.calls)
            assert calls['order.import']==len(confirm)+(2 if phase in ('mixed','failed') else 0),calls
            assert len(port.orders)==previous+calls['order.import']
            assert not any(k in calls for k in ('order.audit','order.stage_audit'))
            if phase=='store_conflict':
                assert not port.calls and report['before_tasks']==report['after_tasks']
                checks.append('同编码平台门店身份变化，双仓均在预览前停下，未请求平台')
            if phase=='store_address':
                assert [(ids[t['number']],t['stage']) for t in report['after_tasks']]==[(C,'IMPORTED')]
                checks.append('河北缺址未下单，山东按原流程核准一张，均为合成平台')
            if phase.startswith('company_'):
                assert not calls['sync.start']
                if only_check:
                    assert not (calls.keys()-{'order.probe','order.lookup'}),calls
                    assert report['before_tasks']==report['after_tasks']
                    checks.append('核验前后原任务一致，无库存采集、文件预览、下单和付款')
                elif phase in ('company_go','company_resume'):
                    assert calls['order.preview']==len(confirm)
                    assert all(t['internal'] for t in report['after_tasks'] if ids[t['number']] in wanted)
                elif phase=='company_unknown':
                    assert any(t['stage']=='IMPORT_UNKNOWN' for t in report['after_tasks'])
            if phase in ('lookup','original','verify','company_lookup','company_recover'):
                assert not (calls.keys()-{'order.lookup','order.payment_detail'}),calls
                assert calls['order.lookup']==len(wanted)
            if phase in ('continue','remaining','repair','edit','lookup','verify','original','other','other_confirm'):
                assert not calls['sync.start']
            if phase=='other':
                assert not port.calls
            if phase in ('first','mixed'):
                assert len(report['pending_in_list'])==(1 if phase=='first' else 2)
                assert len(page.chosen)==len(wanted)
            checks.append('仅本次授权仓单提交，原任务复核不重发，未执行平台审核')
            report['passed']=True
        except BaseException:
            report['error']=traceback.format_exc()
            save(app.activeModalWidget() or win,'未通过现场')
        finally:
            timer.stop()
            catalog_session_ui.manager=original
            report.update(after=len(port.orders),seconds=round(time.monotonic()-started,3))
            data=json.dumps(port.orders,ensure_ascii=False,indent=2)
            (out/('simulation-'+phase+'.json')).write_text(data,encoding='utf-8')
            history.write_text(data,encoding='utf-8')
            (out/(phase+'-report.json')).write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
            win.job_dirty=False
            win._discard_close=True
            if report['passed']:
                win.close()
            else:
                app.exit(1)
    QTimer.singleShot(0,run)
