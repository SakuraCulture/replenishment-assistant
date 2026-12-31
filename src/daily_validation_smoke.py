"""Windows acceptance. Drive normal widgets on a sealed test work directory."""
from contextlib import closing
from pathlib import Path
import hashlib
import json
import os
import sqlite3
import sys
from time import monotonic, time
import traceback

from PySide6.QtCore import Qt, QEventLoop, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (QApplication, QDialog, QLabel, QMessageBox, QPushButton)


class Session:
    def __init__(self, app, win, folder):
        self.app, self.win = app, win
        self.root = folder.resolve()
        self.path = Path(win.work_repository.path).resolve()
        self.spec = json.loads((self.root/'validation.json').read_text('utf8'))
        self.case = self.spec['case']
        if (self.path.parent != self.root/'settings'
                or any(Path(os.environ[k]).resolve() != self.root/sub for k, sub in
                       [('REPLENISHMENT_DATA_DIR', 'settings'), ('LOCALAPPDATA', 'local'),
                        ('APPDATA', 'roaming'), ('TEMP', 'temp')])
                or self.spec.get('live_platform') is not False
                or self.spec.get('isolated') is not True
                or (self.case != 'census' and self.spec.get('synthetic') is not True)):
            raise ValueError('仅支持隔离回归样本')
        self.desk = win.fulfillment
        self.report = dict(case=self.case, passed=False, frozen=bool(getattr(sys,'frozen',False)),
                           title=win.windowTitle(), steps=[], screens=[], simulated_reads=[], live_platform=False)
        if self.report['frozen']:
            with open(sys.executable, 'rb') as f:
                self.report['sha256'] = hashlib.file_digest(f,'sha256').hexdigest()

    def save(self):
        path = self.root/(self.case+'-result.json')
        path.write_text(json.dumps(self.report, ensure_ascii=False, indent=2, default=str),'utf8')

    def log(self, action, **values):
        self.report['steps'].append(dict(t=time(), action=action, **values))
        self.save()

    def shot(self, name, target=None):
        self.app.processEvents()
        name = self.case+'-'+name+'.png'
        if not (target or self.win).grab().save(str(self.root/name)):
            raise IOError(name)
        self.report['screens'].append(name)
        self.save()

    def tick(self, ms=35):
        loop = QEventLoop()
        QTimer.singleShot(ms, loop.quit)
        loop.exec()

    def until(self, fn, name='等待业务界面就绪', seconds=40):
        deadline = monotonic()+seconds
        while not fn():
            if monotonic() > deadline:
                active = self.app.activeModalWidget() or self.app.activeWindow() or self.win
                raise TimeoutError((name, self.win.status.text(), active.windowTitle()))
            self.tick()

    def click(self, control):
        assert control.isEnabled() and control.isVisible(), (control.text(),control.isVisible(),control.isEnabled())
        start = monotonic()
        from PySide6.QtWidgets import QCheckBox, QStyle, QStyleOptionButton
        if isinstance(control, QCheckBox):
            # A stretched checkbox may have hundreds of non-interactive pixels to
            # the right of the label. Click the native indicator, even at high DPI.
            option = QStyleOptionButton()
            control.initStyleOption(option)
            hit = control.style().subElementRect(QStyle.SubElement.SE_CheckBoxIndicator, option, control)
            assert hit.isValid() and control.rect().contains(hit.center())
            before = control.isChecked()
            QTest.mouseClick(control, Qt.MouseButton.LeftButton, pos=hit.center())
            assert control.isChecked()!=before, control.text()
        else:
            QTest.mouseClick(control, Qt.MouseButton.LeftButton)
        self.app.processEvents()
        return round((monotonic()-start)*1000,1)

    def button(self, target, text):
        return next(b for b in target.findChildren(QPushButton) if b.text()==text and b.isVisible())

    def settle(self):
        page = self.desk.current
        if self.desk.stage == 'jst':
            self.until(lambda: page.data is not None and not page.reading, '库存分配')
        else:
            self.until(lambda: page.reader.active is None and page.reader.pending is None
                       and page.table.isEnabled() and hasattr(page,'count'), '环节 '+str(page.stage))
        return page

    def goto(self, name):
        from fulfillment_layout import TITLES
        start = monotonic()
        if not self.desk.isVisible():
            self.win.show_section(3)
        duration = self.click(self.desk.nav[name])
        self.until(lambda: self.desk.stage==name, TITLES[name])
        page = self.settle()
        guide = self.desk.guidance
        assert guide.isVisible() and TITLES[name] in guide.text()
        self.log(TITLES[name], guidance=guide.text(), click_ms=duration, ready_ms=round((monotonic()-start)*1000,1),
                 count=len(page.records) if name=='jst' else page.count)
        return page

    def group(self, page, key):
        from fulfillment_data import GROUPS
        view = page.layout_bridge
        row = next(i for i,(k,_) in enumerate(GROUPS[page.view]) if k==key)
        item = view.groups.item(row)
        view.groups.scrollToItem(item)
        QTest.mouseClick(view.groups.viewport(), Qt.MouseButton.LeftButton,
                         pos=view.groups.visualItemRect(item).center())
        self.settle()
        assert view.group_key()==key

    def offline(self, owner, folder, path, warehouses, purpose, resume, scope, progress, cancel, **kwargs):
        self.report['simulated_reads'].extend(warehouses)
        return {'batch':{'purpose':purpose,'items':[
            {'account':{'warehouse':wh},'error':{'code':'CONTROL_NOT_READY','message':'隔离样本未连接库存'}}
            for wh in warehouses]},'stopped':False}

    def checkpoint(self, key):
        (self.root/(key+'.requested')).write_text(str(time()),'utf8')
        self.until(lambda:(self.root/(key+'.ready')).exists(),key)
        self.log(key)

    def census(self):
        import order_lifecycle as lc
        import business_decisions as decision
        self.win.show_section(0)
        self.tick(260)
        guide = self.win.findChild(QLabel, 'dailyFlowGuide')
        assert guide and guide.isVisible()
        self.log('首页', guidance=guide.text())
        self.shot('00-首页')
        page = self.goto(None)
        if page.start.text()!=self.spec['day'] or page.end.text()!=self.spec['day']:
            page.start.setText(self.spec['day'])
            page.end.setText(self.spec['day'])
            page.query()
            self.settle()
        records = list(page.records)
        self.shot('01-总览')
        states = {h['number']:h['status'] for h in records}
        waiting = [h['number'] for h in records if h['next']=='return' and not decision.needs_person(h,'return')]
        self.log('日常单总览', states=states, waiting=waiting)
        assert len(states)==6 and len(waiting)==4, states
        details = {h['number']:lc.snapshot(self.path,h,fulfillment=True)['status'] for h in records}
        assert details==states, (details,states)
        self.log('仓单详情', detail=details)
        for i,name in enumerate(('return','operations','jst','payment','receipt','history'),2):
            child = self.goto(name)
            self.shot('%02d-'%i+name)
            if name=='jst':
                values = {v['head']['number']:[v['state'],v['reason']] for v in child.records}
                self.log('库存分配状态', rows=values)
                assert set(values)==set(states), values
                for n,state in states.items():
                    assert state==('待回传' if n in waiting else '待分配'), state
                    assert values[n][0]==('waiting' if n in waiting else 'pending'), (n,values[n])
        self.goto(None)
        assert not self.report['simulated_reads']

    def scope(self):
        from lifecycle_ui import Review
        from PySide6.QtWidgets import QTableView
        page = self.goto('operations')
        bridge = page.layout_bridge
        self.group(page,'all')
        self.log('签发范围', total=page.count, page=len(page.records))
        assert page.count==54
        self.click(bridge.select_all)
        self.until(lambda:len(page.checked)==54, '双仓跨页勾选')
        page.warehouse_filter.setCurrentText('河北仓')
        self.settle()
        chosen = page.action_heads()
        assert len(page.checked)==54 and len(chosen)==27 and all(h['warehouse']=='河北仓' for h in chosen)
        self.log('筛选只保留河北',displayed=page.count,checked=len(page.checked),
                 eligible_by_filter=[h['number'] for h in chosen])
        self.shot('01-双仓筛河北')
        self.checkpoint('上游更正')

        original = list(page.checked.values())
        def saved():
            with closing(sqlite3.connect(self.path)) as db:
                return {h['number']:db.execute("SELECT version,digest FROM lifecycle_versions "
                        "WHERE oid=? AND warehouse=? AND stage='operations' ORDER BY version",
                        (h['oid'],h['warehouse'])).fetchall() for h in original}

        def authorize(n):
            timer = QTimer(self.win)
            seen = set()
            errors = []
            def handle():
                modal = self.app.activeModalWidget()
                if modal is None or modal in seen:
                    return
                try:
                    if isinstance(modal,QMessageBox):
                        seen.add(modal)
                        errors.append((modal.text(),modal.detailedText()))
                        self.shot('消息-'+str(n),modal)
                        modal.reject()
                    elif isinstance(modal,Review):
                        seen.add(modal)
                        self.log('核对本次签发', expected=n, count=modal.review_count)
                        assert modal.review_count==n
                        self.shot('02-保存'+str(n),modal)
                        if n==25:
                            detail = next(b for b in modal.findChildren(QPushButton) if '未采用的原因' in b.text())
                            QTimer.singleShot(200,handle)
                            self.click(detail)
                            assert '明细' in seen and not errors
                        if not modal.complete.isChecked():
                            modal.complete.click()
                        self.click(modal.save)
                    elif modal.windowTitle()=='未采用的仓单':
                        seen.add(modal)
                        self.shot('03-未采用',modal)
                        model=modal.findChild(QTableView).model()
                        rows=[[model.index(i,k).data() for k in range(model.columnCount())] for i in range(model.rowCount())]
                        self.log('未采用的原单和原因', rows=rows)
                        assert {row[0] for row in rows}=={self.spec['stale'],self.spec['missing']}
                        assert any('尚未收到' in row[-1] for row in rows)
                        assert any('已更新' in row[-1] for row in rows)
                        seen.add('明细')
                        QTest.keyClick(modal,Qt.Key.Key_Escape)
                except Exception:
                    errors.append(traceback.format_exc())
                    modal.reject()
            timer.timeout.connect(handle)
            timer.start(120)
            try:
                self.click(bridge.buttons['采用回传并运营签发'])
            finally:
                timer.stop()
                timer.deleteLater()
            assert not errors and seen,errors
            self.settle()
            self.tick(300)

        assert not any(saved().values())
        authorize(25)
        first = saved()
        self.log('首次保存',versions=first)
        assert len(first)==54 and sum(bool(v) for v in first.values())==25
        self.checkpoint('补回传')
        self.click(bridge.buttons['清空勾选'])
        self.group(page,'pending')
        assert page.count==2, (page.count, page.note.text())
        self.click(bridge.buttons['勾选本页'])
        assert {h['number'] for h in page.action_heads()}=={self.spec['stale'],self.spec['missing']}
        self.shot('04-只补未办')
        self.log('只补两张', numbers=[h['number'] for h in page.action_heads()])
        authorize(2)
        with closing(sqlite3.connect(self.path)) as db:
            final = db.execute("SELECT warehouse,version,digest FROM lifecycle_versions WHERE stage='operations'").fetchall()
        assert len(final)==27 and all(row[:2]==('河北仓',1) for row in final)
        assert all(('河北仓',v[0][0],v[0][1]) in final for v in first.values() if v)
        assert page.count==0 and '山东仓' not in self.report['simulated_reads']
        self.log('已完成25张原版本不变，补办2张', total=len(final), versions=final)
        self.shot('05-全部签发')

    def redo(self):
        import jst_orders
        from jst_ui import GenerationDialog
        import work_repository as wr
        page = self.goto('jst')
        page.warehouse.setCurrentText('河北仓')
        self.tick(150)
        def snapshot():
            result = {}
            with closing(wr.read_connection(self.path)) as db:
                for r in page.records:
                    h=r['head']
                    if h['warehouse']!='河北仓':
                        continue
                    gid=jst_orders.active(db,h)
                    record=jst_orders.get(self.path,gid) if gid else {}
                    result[h['number']]=dict(gid=gid, batch=record.get('batch_id'),
                        qty=record.get('summary',{}).get('quantity'), locked=jst_orders.locked(db,h),
                        revision=h['revision'], basis=record.get('basis'), association=r.get('auto_internal'))
            return result
        old=snapshot()
        self.log('两个旧批次',before=old, pages=page.desk_layout.pages)
        assert len(old)==52 and page.desk_layout.pages==2 and all(v['gid'] for v in old.values())
        def select_child(batch=None):
            for i in range(page.table.topLevelItemCount()):
                node=page.table.topLevelItem(i)
                leaf=node.child(0)
                number=leaf.text(0).split(' · ')[-1]
                if old[number]['batch']==batch:
                    continue
                node.setExpanded(True)
                page.table.scrollToItem(leaf)
                page.table.setCurrentItem(leaf)
                QTest.keyClick(page.table,Qt.Key.Key_Space)
                assert leaf.checkState(0)==Qt.CheckState.Checked
                return number
            raise AssertionError('本页找不到另一历史批次')
        # Start with page 2 so an order from the other batch can always be selected.
        self.click(page.desk_layout.following)
        a=select_child()
        self.shot('01-第二页选单')
        self.click(page.desk_layout.previous)
        b=select_child(old[a]['batch'])
        assert len(page.effective_keys())==2
        primary=[a,b]+[n for n in old if n not in (a,b)][:25]
        self.log('27张目标仓单及25张翻页对照单',scope=primary,others=[n for n in old if n not in primary],
                 checked=[a,b],button=page.reallocate_btn.text())
        self.shot('02-两页两单')
        live_redo=self.spec.get('fresh_redo') is True
        if live_redo:
            import catalog_sync_ui, warehouse_catalog
            from operating_acceptance import verified_stock
            def replacement(owner,folder,path,whs,purpose,resume,scope,progress,cancel,**kwargs):
                self.report['simulated_reads'].extend(whs)
                assert list(whs)==scope==['河北仓'] and purpose=='default_catalog' and resume is None
                data=warehouse_catalog.Repository(self.path.parent).catalogs()['河北仓']
                ack=verified_stock(self,'河北仓','hb-new',dict(id='hb-refresh'),'410017',data,progress,cancel,stock=6500)
                self.report['new_stock']=ack['batch']['items'][0]['adoption']
                return ack
            catalog_sync_ui.collect_scoped=replacement
        self.click(page.reallocate_btn)
        self.until(lambda:any(isinstance(v,GenerationDialog) and not v.previewing
                  for v in self.win.production_tasks.views.values()) and self.report['simulated_reads'],'模拟断线')
        dlg=next(v for v in self.win.production_tasks.views.values() if isinstance(v,GenerationDialog))
        if live_redo:
            assert self.report['simulated_reads']==['河北仓'] and 'new_stock' in self.report
            self.shot('03-本次新资料',dlg)
        else:
            self.log('刷新失败',message=dlg.status.text())
            assert not dlg.plan and snapshot()==old
            self.shot('03-原占用保护',dlg)
            self.click(dlg.cached_btn)
        self.until(lambda:dlg.plan and dlg.generate_btn.isEnabled(),'重新分配')
        plans=dlg.plan['payload']['plans']
        checked=[r['head']['number'] for r in plans]
        self.log('核对重算',numbers=checked,summary=[r['summary'] for r in plans])
        assert set(checked)=={a,b} and snapshot()==old
        self.shot('04-原两批次重做',dlg)
        self.click(dlg.generate_btn)
        self.until(lambda:dlg.receipt and dlg.worker is None,'提交重做')
        self.log('确认回执',generated=dlg.receipt['generated'],errors=dlg.receipt['errors'])
        assert not dlg.receipt['errors'] and len(dlg.receipt['generated'])==2
        if live_redo:
            self.tick(400)
        if any(v is dlg and v.isVisible() for v in self.app.topLevelWidgets()):
            self.shot('05-重做回执',dlg)
            dlg.close()
        else:
            self.shot('05-重做回执已回主表')
        self.tick(500)
        self.settle()
        page.refresh()
        self.settle()
        new=snapshot()
        changed=[n for n in old if old[n]!=new[n]]
        self.log('逐单重算对照',after=new,changed=changed)
        assert set(changed)=={a,b} and len(new)==52
        assert new[a]['batch']==new[b]['batch'] and new[a]['batch'] not in [old[a]['batch'],old[b]['batch']]
        assert {new[a]['gid'],new[b]['gid']}==set(dlg.receipt['generated'])
        if live_redo:assert self.report['simulated_reads']==['河北仓']

    def stock(self):
        from jst_ui import GenerationDialog
        import catalog_sync_ui
        import jst_orders
        import work_repository as wr
        import warehouse_catalog
        import jst_results_ui
        failed='河北仓' if self.case=='restored' and self.spec.get('failed_warehouse')=='河北仓' else '山东仓'
        good='山东仓' if failed=='河北仓' else '河北仓'
        prefix='hb' if failed=='河北仓' else 'sd'
        unavailable={failed}
        samples=warehouse_catalog.Repository(self.path.parent).catalogs()
        calls=[]
        locked=dict(batch_id=prefix+'-batch', item_ids=[prefix+'-frozen'], recover_only=True)
        attempts=[]
        real=self.spec.get('operating_stock') is True and self.case in ('restored','auto_fetch')
        native=('410002' if failed=='河北仓' else '410001') if real else prefix+'-native'
        def accepted(resume):
            assert set(resume)==set(locked)|{'native_task_ref','recovery_remaining','recovery_until'}
            assert all(resume[k]==v for k,v in locked.items())
            assert resume['native_task_ref']==native
            assert resume['recovery_remaining']==3-len(attempts)
            if attempts:
                assert resume['recovery_until']==attempts[0]['recovery_until']
            assert 0<resume['recovery_until']-time()*1000<=120001
            attempts.append(resume)

        def collect(owner, folder, path, whs, purpose, resume, scope, progress, cancel, **kwargs):
            wh,=whs
            calls.append((wh,resume))
            if self.case in ('restored','auto_fetch') and wh==failed:
                assert scope==[wh] and purpose=='default_catalog'
                if sum(w==wh for w,_ in calls)==1:
                    assert resume is None
                elif wh in unavailable:
                    accepted(resume)
                else:
                    assert resume==locked
                self.report['simulated_reads'].append(wh)
                account={'warehouse':wh}
                if real:
                    from jst_one_click_fixture import Component
                    account=next(a for a in Component(self.path.parent/'jst_catalog_sync').accounts if a['warehouse']==wh)
                item=dict(account=account,id=prefix+'-frozen',native={'nativeTaskRef':native})
                if resume and (wh not in unavailable or self.case=='auto_fetch'):
                    if real:
                        from operating_acceptance import verified_stock
                        return verified_stock(self,wh,locked['batch_id'],item,native,samples[wh],progress,cancel)
                    data=samples[wh]
                    item.update(stage='APPLIED',adoption=dict(warehouse=wh,purpose=purpose,apply_id='isolated-'+wh,
                                revision=data['revision'],source_sha256=data['source_sha256']))
                else:
                    item.update(stage='ACCEPTED',error=dict(code='DOWNLOAD_FAILED',message='隔离样本下载超时'))
                return {'batch':dict(id=locked['batch_id'],purpose=purpose,items=[item]),'stopped':False}
            if wh in unavailable:
                return self.offline(owner,folder,path,whs,purpose,resume,scope,progress,cancel,**kwargs)
            self.report['simulated_reads'].append(wh)
            if real:
                from operating_acceptance import verified_stock
                return verified_stock(self,wh,'other-batch',dict(id='other-item'),'410003',samples[wh],progress,cancel)
            data=samples[wh]
            return {'batch':{'purpose':purpose,'items':[{'account':{'warehouse':wh},
                    'adoption':dict(warehouse=wh,purpose=purpose,apply_id='isolated-'+wh,
                                    revision=data['revision'],source_sha256=data['source_sha256'])}]},'stopped':False}
        catalog_sync_ui.collect_scoped=collect
        if self.case=='restored':
            def reopen(host, whs, purpose, owner):
                assert whs==[failed]
                r=collect(host,None,self.path,whs,purpose,locked,whs,None,None)
                return [r['batch']['items'][0]['adoption']]
            catalog_sync_ui.open_sync=reopen
        page = self.goto('jst')
        heads=[r['head'] for r in page.records]
        assert len(heads)==4
        def read():
            with closing(wr.read_connection(self.path)) as db:
                return {h['number']:jst_orders.active(db,h) for h in heads}
        def prepare(wh):
            page.clear_selection()
            page.warehouse.setCurrentText(wh)
            self.tick(100)
            for i in range(page.table.topLevelItemCount()):
                node=page.table.topLevelItem(i)
                node.setExpanded(True)
                page.table.setCurrentItem(node)
                QTest.keyClick(page.table,Qt.Key.Key_Space)
            selected=[h['number'] for h in heads if jst_results_ui.service.key(h) in page.effective_keys()]
            self.log('本次分配',selected=selected,warehouse=wh,button=page.prepare_btn.text())
            assert len(selected)==(4 if wh=='全部仓' else 2)
            self.click(page.prepare_btn)
            def visible():
                return next((v for v in self.win.production_tasks.views.values() if isinstance(v,GenerationDialog)
                             and v.isVisible() and not v.previewing),None)
            self.until(visible,'分配界面',140 if self.case=='restored' else 40)
            dialog=visible()
            self.until(lambda:dialog.plan or not dialog.previewing,'分配预览')
            assert dialog.plan,(dialog.status.text(),dialog.stock_failures)
            return dialog
        def validate(dialog, expected, caption):
            plans=dialog.plan['payload']['plans']
            summary=[dict(number=r['head']['number'],wh=r['head']['warehouse'],demand=r['rows'][0]['demand'],
                          allocation=r['rows'][0]['quantity'],stock=r['rows'][0].get('stock'),
                          remaining=r['rows'][0].get('before')) for r in plans]
            self.log(caption,rows=summary,failures=dialog.stock_failures,reads=list(self.report['simulated_reads']))
            self.shot(caption,dialog)
            assert [(int(float(a['demand'])),int(float(a['allocation']))) for a in summary]==expected,summary
            assert sum(int(float(a['allocation'])) for a in summary)==10
        def commit(dialog):
            if dialog.accept_issues.isVisible() and not dialog.accept_issues.isChecked():
                dialog.accept_issues.click()
            self.click(dialog.generate_btn)
            self.until(lambda:dialog.receipt and dialog.worker is None,'确认分配')
            self.log('接受分配',generated=dialog.receipt['generated'],errors=dialog.receipt['errors'],active=read())
            assert not dialog.receipt['errors']
            if dialog.stock_failures:
                assert len(dialog.receipt['generated'])==len(dialog.receipt['completed_stock_scope'])
                assert '未保存 2 张' in dialog.scope_hint.text(),dialog.scope_hint.text()
                self.log('按原选四张保留待刷新范围',caption=dialog.scope_hint.text(),detail=dialog.summary.text())
            assert len(dialog.receipt['generated'])==(4 if self.case=='auto_fetch' else 2)
            from shiboken6 import isValid
            if isValid(dialog) and (self.case!='restored' or not dialog.stock_failures):
                dialog.close()
            self.tick(350)
            self.settle()
        dlg=prepare('河北仓' if self.case=='stale' else '全部仓')
        if self.case=='auto_fetch':
            plans=dlg.plan['payload']['plans']
            found={wh:[(p['rows'][0]['demand'],p['rows'][0]['quantity']) for p in plans
                       if p['head']['warehouse']==wh] for wh in ('河北仓','山东仓')}
            self.log('原任务续取后两仓预览',calls=calls,found=found,failures=dlg.stock_failures)
            self.shot('01-同任务续取成功',dlg)
            assert not dlg.stock_failures and not any(read().values())
            assert len(attempts)==1 and [r for w,r in calls if w==failed]==[None,*attempts]
            assert [r for w,r in calls if w=='河北仓']==[None]
            expected=[(6,6),(8,4)] if self.spec.get('order')==['U','T'] else [(8,8),(6,2)]
            assert all([(int(float(a)),int(float(b))) for a,b in v]==expected for v in found.values())
            if 'order' in self.spec:
                from operating_acceptance import check_preview
                check_preview(self,plans)
            commit(dlg)
            assert all(read().values()) and len(calls)==3
            self.shot('02-两仓已保存')
            return
        validate(dlg,[(8,8),(6,2)],'01-库存10预览8和2')
        assert not any(read().values())
        if self.case=='stale':
            self.checkpoint('前序改为6')
            messages=[]
            timer=QTimer(self.win)
            def reject():
                m=QApplication.activeModalWidget()
                if isinstance(m,QMessageBox):
                    messages.append([m.text(),m.detailedText()])
                    self.shot('02-旧预览阻断',m)
                    m.reject()
            timer.timeout.connect(reject)
            timer.start(160)
            try:
                self.click(dlg.generate_btn)
                self.until(lambda:dlg.worker is None,'旧预览终止')
            finally:
                timer.stop()
            self.log('旧预览',messages=messages,status=dlg.status.text(),receipt=dlg.receipt,active=read())
            self.shot('02-旧预览未落库',dlg)
            assert not any(read().values()) and dlg.receipt is None
            assert not dlg.generate_btn.isEnabled() and dlg.plan is None
            assert 'BH-T-ZC-HB' in dlg.status.text() and '回传或运营签发已更新' in dlg.status.text()
            dlg.close()
            self.tick(350)
            page.refresh()
            self.settle()
            dlg=prepare('河北仓')
            validate(dlg,[(6,6),(6,4)],'03-重新预览6和4')
            commit(dlg)
        else:
            assert list(dlg.stock_failures)==[failed]
            commit(dlg)
            before=read()
            assert len([v for v in before.values() if v])==2
            assert all(bool(before[h['number']])==(h['warehouse']==good) for h in heads)
            unavailable.clear()
            if self.case=='restored':
                prior=dlg
                assert prior.stock_records_btn.isVisible() and prior.stock_records_btn.isEnabled()
                self.shot('02-仅'+good+'已保存',prior)
                self.click(prior.stock_records_btn)
                def recovered():
                    return next((v for v in self.win.production_tasks.views.values() if isinstance(v,GenerationDialog)
                        and v is not prior and v.isVisible() and not v.previewing and v.plan),None)
                self.until(recovered,'已保存另仓后续办原库存任务')
                dlg=recovered()
                self.log('只接续原'+failed+'任务',calls=calls,title=dlg.windowTitle(),remaining=dlg.task_scope,
                         old_receipt=prior.receipt['generated'])
                assert dlg.task_scope=='2 张仓单' and read()==before and not dlg.stock_failures
                assert all(p['head']['warehouse']==failed for p in dlg.plan['payload']['plans'])
                assert len(attempts)==4 and [r for w,r in calls if w==failed]==[None,*attempts,locked]
                assert [r for w,r in calls if w==good]==[None]
                prior.close()
            else:
                dlg=prepare('山东仓')
            if self.case=='missing':
                message=dlg.review.supply.text()
                self.log('整仓无对应SKU',supply=message,details=dlg.review.definition.text())
                self.shot('02-商品缺失',dlg)
                assert '预计分配 待核' in message and '未满足 待核' in message and '待核需求 14' in message
                assert all(p['summary']['issues']==1 for p in dlg.plan['payload']['plans'])
                dlg.accept_issues.setChecked(True)
                self.click(dlg.generate_btn)
                self.until(lambda:dlg.receipt and dlg.worker is None,'保留未安排原任务')
                self.log('分配待核回执',message=dlg.status.text(),generated=dlg.receipt['generated'])
                self.shot('03-待核回执',dlg)
                assert not dlg.receipt['generated']
                assert len(dlg.receipt['zero_review'])==2
                for text in (dlg.status.text(),dlg.allocation_outcome(dlg.receipt)[1]):
                    assert '分配待核 2 张' in text and '零分配' not in text and '待处理 0' not in text,text
                assert '重新分配' in dlg.status.text() and dlg.allocation_outcome(dlg.receipt)[0]=='REVIEW'
                if not dlg.recovery_btn.isVisible():
                    self.click(dlg.basis_btn)
                self.click(dlg.recovery_btn)
                self.until(lambda:'已核实' in dlg.status.text(),'恢复原批回执')
                self.log('恢复后仍待核',message=dlg.status.text())
                self.shot('03b-恢复原批回执',dlg)
                assert '分配待核 2 张' in dlg.status.text() and '重新分配' in dlg.status.text()
                dlg.close()
                self.tick(350)
                page.refresh()
                self.settle()
                import order_lifecycle
                status={h['number']:order_lifecycle.snapshot(self.path,h,fulfillment=True)['status']
                        for h in heads if h['warehouse']=='山东仓'}
                self.log('山东待核，河北保持',states=status,active=read())
                self.shot('04-待核未结束')
                assert read()==before
                assert set(status.values())=={'分配待核'},status
                return
            validate(dlg,[(8,8),(6,2)],'02-只恢复'+failed)
            commit(dlg)
            after=read()
            assert all(after.values()) and all(not v or after[k]==v for k,v in before.items())
            expected=[good]+[failed]*(6 if self.case=='restored' else 2)
            assert sorted(self.report['simulated_reads'])==sorted(expected)
        self.shot('04-分配后')

    stale = missing = stock

    def parallel(self):
        from threading import Event
        import jst_fulfillment
        import order_lifecycle
        from jst_auto_order_ui import open_background_orders
        from order_analytics_ui import open_analytics,AnalyticsWidget
        from order_amendments_ui import Editor
        from special_ui import Desk
        from policy_workbench_editor import PolicyWorkbenchEditor
        from policy_targets import Catalog
        from PySide6.QtWidgets import QLineEdit
        center=self.win.production_tasks
        incoming = {}
        released = {}
        calls=[]
        def block(key, progress, cancel):
            calls.append(key)
            incoming[key].set()
            progress('平台测试适配器等待回执')
            if not released[key].wait(90) or cancel.is_set():
                raise ValueError('隔离测试等待超时')
            return key
        def gate(key):
            incoming[key],released[key]=Event(),Event()
        def take(key):
            gate(key)
            item=center.submit(block,(key,),key,scope='隔离平台响应')
            self.until(incoming[key].is_set)
            return item
        def done(key):
            released[key].set()
            self.until(lambda:not any(i.worker and (key=='河北查原单' or i.title==key)
                                       for i in center.items),'后台结果通知')
            self.tick(180)
        def recover(path, keys, owner, action, approved, *, progress,cancel,queued):
            assert list(keys)==[self.spec['online']] and action=='recover' and queued
            block('河北查原单',progress,cancel)
            return [dict(online=keys[0],stage='IMPORT_UNKNOWN',ok=False,reason='原导入待核，模拟回查超时')]
        def foreground(control):
            target=control.window()
            target.raise_()
            target.activateWindow()
            control.setFocus()
            self.tick(220)
            assert control.hasFocus(),str(self.app.focusWidget())

        try:
            jst_fulfillment.run_order_actions=recover
            page=self.goto('jst')
            gate('河北查原单')
            orders=open_background_orders(page,self.win,[self.spec['online']])
            self.until(lambda:orders.records and not orders.busy,'原订单列表')
            orders.select(True)
            assert [r['online'] for r in orders.selected()]==[self.spec['online']]
            self.shot('01-原单',orders)
            self.click(orders.buttons['recover'])
            self.until(incoming['河北查原单'].is_set,'启动原单查询')
            assert orders.busy
            orders.close()
            self.tick(250)
            self.log('核对原单已转后台',calls=calls.copy(),hidden=not orders.isVisible(),busy=orders.busy)
            self.click(self.win.top_nav[0])
            home=self.win.home_console
            board=home.decisions
            online=self.spec['online']
            self.until(lambda:home.tasks.data and any(r['online']==online for r in home.metadata.get('platform',([],))[0]),
                       '核实首页已读到真正的原单记录')
            def decisions():
                return [r for r in board.decisions.values() if online in r.search_values]
            self.until(lambda:any(r.key[0]=='work' for r in decisions()),'首页归入机器执行')
            board.search.setText(online)
            self.click(board.filters['机器执行中'])
            assert [(r.key[0],r.category,r.risk) for r in decisions()]==[('work','机器执行中',True)]
            self.log('正在回查只列一项',online=online,rows=len(decisions()),risk=decisions()[0].risk,
                     machine=board.filters['机器执行中'].text(),human=board.filters['需要我办'].text())
            self.shot('01b-原单回查只计一次')
            board.search.clear()
            self.click(self.win.top_nav[3])

            open_analytics(self.win)
            self.tick(200)
            a=self.win.findChild(AnalyticsWidget)
            self.until(lambda:a and a.isVisible() and a.worker is None,'经营分析')
            ms=self.click(a.query_btn)
            self.until(lambda:a.worker is None,'经营分析完成')
            assert a.report,a.note.text()
            self.log('经营分析查询',message=a.note.text(),elapsed=ms,rows=len(a.report['rows']))
            self.shot('02-经营分析')
            for k in [3,4]:
                a.tabs.setCurrentIndex(k)
                self.tick(200)
                if '第1/2' in a.page_note.text():
                    break
            self.log('经营分析明细',page=a.page_note.text())
            self.shot('03-经营分析明细')
            paged=self.click(self.button(a,'下一页 ▶'))
            self.log('翻到次页',ms=paged,page=a.page_note.text(),calls=calls.copy())
            assert a.page==1 and calls==['河北查原单']
            self.shot('04-第二页')
            self.win.tracking_tabs.setCurrentIndex(0)

            def edit():
                stage=self.goto('operations')
                self.group(stage,'all')
                stage.warehouse_filter.setCurrentText('山东仓')
                self.settle()
                stage.search.setText('BH-')
                QTest.keyClick(stage.search,Qt.Key.Key_Return)
                self.settle()
                idx=next(i for i,h in enumerate(stage.records) if h['store']=='U')
                stage.table.setCurrentCell(idx,1)
                self.tick()
                control=stage.layout_bridge.adjust_operations
                ms=self.click(control)
                self.until(lambda: any(isinstance(v,Editor) and v.isVisible() for v in self.app.topLevelWidgets()),'商品决策')
                e=next(v for v in self.app.topLevelWidgets() if isinstance(v,Editor) and v.isVisible())
                assert e.head['store']=='U' and e.head['warehouse']=='山东仓'
                sku=e.model.codes[0]
                e.operator.setText('隔离验收员')
                e.reason.setText('核对山东仓单_'+sku)
                assert e.model.setData(e.model.index(0,e.model.quantity),'11')
                self.log('调整无关门店',number=e.head['number'],ms=ms,changes=e.model.edits.copy())
                return e,stage,sku
            editor,stage,sku=edit()
            self.shot('05-后台查河北时调整山东需求',editor)
            def confirm():
                modal=self.app.activeModalWidget()
                if not modal:
                    QTimer.singleShot(100,self.win,confirm)
                elif modal.windowTitle()=='核对手动更正':
                    self.shot('06-保存核对',modal)
                    self.button(modal,'确认保存更正').click()
                elif isinstance(modal,QMessageBox):
                    self.log('保存提示',message=modal.text(),detail=modal.detailedText())
                    modal.reject()
                else:
                    QTimer.singleShot(100,self.win,confirm)
            QTimer.singleShot(200,self.win,confirm)
            before=editor.snapshot['version']
            h=editor.head
            self.click(editor.review)
            self.until(lambda: not any(isinstance(v,Editor) and v.isVisible() for v in self.app.topLevelWidgets()),'保存山东调整')
            self.settle()
            import order_amendments
            persisted=order_amendments.read(self.path,h,'operations')
            self.log('后台等待期间保存成功',old=before,updated=persisted['version'],pending=calls.copy())
            assert persisted['version']==before+1 and not released['河北查原单'].is_set()
            foreground(stage.search)
            selection=stage.search.text()
            done('河北查原单')
            self.until(lambda:any(r.key[0]=='jst-original' for r in decisions()),'回查超时待人工处理')
            assert [(r.key[0],r.category,r.risk) for r in decisions()]==[('jst-original','需要我办',True)]
            self.log('回查超时转人工',online=online,rows=len(decisions()),category=decisions()[0].category,
                     risk=decisions()[0].risk)
            self.log('查单结束',focus=stage.search.hasFocus(),filter=stage.search.text(),active=str(self.app.focusWidget()))
            self.shot('07-归位核对')
            assert stage.search.hasFocus() and stage.search.text()==selection
            assert calls==['河北查原单']

            upload=take('翱象上传')
            policy=Desk(self.win,'policy')
            policy.actor.setText('隔离验收员')
            draft=PolicyWorkbenchEditor(policy,Catalog(self.path))
            draft.show()
            self.tick(300)
            draft.name.setText('测试活动_草稿')
            saved=self.click(self.button(draft,'保存草稿'))
            assert draft.saved and upload.worker, draft.error.text()
            draft.name.setText('测试活动_待补充')
            foreground(draft.name)
            self.shot('08-上传期间保存政策草稿',draft)
            done('翱象上传')
            self.log('政策保存及未提交编辑',ms=saved,focus=draft.name.hasFocus(),name=draft.name.text(),
                     saved=draft.saved['sha'],worker=upload.state)
            assert draft.name.hasFocus() and draft.name.text()=='测试活动_待补充'
            draft.hide()
            draft.deleteLater()
            policy.deleteLater()
            self.tick(350)
            sync=take('翱象实收同步')
            e,stage,sku=edit()
            e.model.setData(e.model.index(0,e.model.quantity),'7')
            changes=dict(e.model.edits)
            search=e.products.search
            search.setText(sku)
            foreground(search)
            self.shot('09-同步时编辑',e)
            done('翱象实收同步')
            self.log('异步通知保留编辑',focus=search.hasFocus(),filter=search.text(),
                     unsaved=e.model.edits,worker=sync.state)
            assert changes==e.model.edits and search.text()==sku and search.hasFocus()
            self.checkpoint('并行同单更正')
            msgs=[]
            timer=QTimer(self.win)
            def capture():
                modal=self.app.activeModalWidget()
                if isinstance(modal,QMessageBox):
                    msgs.append([modal.text(),modal.detailedText()])
                    self.shot('10-同单冲突',modal)
                    modal.reject()
                elif modal and modal.windowTitle()=='核对手动更正':
                    modal.reject()
            timer.timeout.connect(capture)
            timer.start(200)
            self.click(e.review)
            timer.stop()
            actual=order_amendments.read(self.path,e.head,'operations')
            self.log('阻断旧窗口保存',messages=msgs,after=actual['version'],unsaved=e.model.edits,calls=calls)
            assert msgs and e.isVisible() and e.model.edits==changes and actual['version']==persisted['version']+1
            # WA_DeleteOnClose and the editor registry both rely on finished.
            # Use the same discard confirmation as an operator, including when
            # a stale edit was refused by the service.
            self.shot('11-未提交的调整',e)
            discard=[]
            def leave_editor():
                dlg=self.app.activeModalWidget()
                if isinstance(dlg,QMessageBox):
                    yes=dlg.button(QMessageBox.StandardButton.Yes)
                    if yes and dlg.windowTitle()=='返回原业务' and '放弃本次调整' in dlg.text():
                        discard.append(dlg.text())
                        yes.click()
                    else:
                        dlg.reject()
            head=e.head
            QTimer.singleShot(0,self.win,leave_editor)
            e.reject()
            self.until(lambda: not self.win.stage_product_editors,'关闭冲突编辑器',5)
            assert len(discard)==1
            self.tick()
            after=order_amendments.read(self.path,head,'operations')
            assert after['version']==actual['version']
            self.log('放弃未提交的调整，已保存版本不变',version=after['version'],prompt=discard[0])
        finally:
            for signal in released.values():
                signal.set()
            self.until(lambda: not any(i.worker for i in center.items),'结束隔离作业',15)

    def actions(self):
        import jst_fulfillment
        import jst_auto_order as jst
        import jst_auto_order_store as tasks
        import xlrd
        from lifecycle_ui import Review

        page=self.goto('jst')
        center=self.win.production_tasks
        online={w:jst._online(h) for w,h in self.spec['heads'].items()}
        calls=[]
        def preflight(path, keys, owner, action, approved=None, *, progress,cancel,queued):
            calls.append((action,list(keys)))
            assert action=='preview' and queued
            return [dict(online=k,stage='PREVIEWED',ok=True,reason='隔离平台预览') for k in keys]
        jst_fulfillment.run_order_actions=preflight
        def receipt(warehouse):
            with closing(sqlite3.connect(self.path)) as db:
                return tasks.read(db, online[warehouse], workbook=True)
        def xls(warehouse):
            row=receipt(warehouse)
            assert row and row['stage']=='PREPARED'
            sheet=xlrd.open_workbook(file_contents=row['workbook']).sheet_by_index(0)
            assert sheet.nrows==2 and sheet.cell_value(1,0)==online[warehouse]
            contents=sheet.cell_value(1,20)
            self.log('读回'+warehouse,online=sheet.cell_value(1,0),items=contents,sha256=row['file_sha'])
            assert contents=={'河北仓':'00000*20','山东仓':'00000*16'}[warehouse]
            return row['file_sha']
        def completed(previous):
            self.until(lambda:len(center.items)>previous and not any(i.worker for i in center.items)
                       and not page.reading,'等待平台制表回执')
            self.tick(200)
            self.settle()
        page.select_visible()
        page.warehouse.setCurrentText('河北仓')
        self.settle()
        self.log('双仓勾选只看河北',all_selected=list(page.chosen),effective=list(page.effective_keys()))
        self.shot('01-河北范围')
        assert len(page.chosen)==2 and len(page.effective_keys())==1
        (self.root/'exports').mkdir()
        page.folder.setText(str(self.root/'exports'))
        assert page.selected_btn.isEnabled()
        page.selected_btn.click()
        self.until(lambda:not page.worker and not page.reading, '完成导出')
        self.log('按勾选导出',export=page.receipt)
        assert len(page.receipt['files'])==1 and not page.receipt['remaining']
        assert [e['gid'] for e in page.last_plan['entries']]==[self.spec['gids']['河北仓']]
        self.shot('02-导出完成')
        checks=[]
        def capture():
            d=self.app.activeModalWidget()
            if isinstance(d, Review):
                checks.append([row[0] for row in d.overview_model.rows])
                self.shot('03-只核对河北不确认付款',d)
                d.reject()
            elif isinstance(d,QMessageBox):
                checks.append(d.text())
                d.reject()
        poll=QTimer(self.win)
        poll.timeout.connect(capture)
        poll.start(100)
        try:
            assert page.payment_selected_btn.isEnabled()
            page.payment_selected_btn.click()
        finally:
            poll.stop()
        self.log('按勾选核对付款后取消',checks=checks)
        assert checks==[[self.spec['heads']['河北仓']['number']]] and page.payment_receipt is None
        self.settle()
        previous=len(center.items)
        assert page.auto_prepare_btn.isEnabled()
        page.auto_prepare_btn.click()
        completed(previous)
        first=xls('河北仓')
        assert not receipt('山东仓') and not calls
        self.shot('04-河北已制表')
        previous=len(center.items)
        self.click(page.desk_layout.platform_btn)
        completed(previous)
        self.log('预览范围',platform=calls)
        assert calls==[('preview',[online['河北仓']])] and not receipt('山东仓')
        page.warehouse.setCurrentIndex(0)
        self.settle()
        assert len(page.chosen)==len(page.effective_keys())==2
        self.shot('05-恢复双仓范围')
        previous=len(center.items)
        page.auto_prepare_btn.click()
        completed(previous)
        assert xls('河北仓')==first and xls('山东仓')
        assert len(calls)==1
        self.log('恢复后仍勾选两仓，河北不重复建号',preview_calls=len(calls),submitted=0,payments=0)

    def file_recovery(self):
        """Exercise the ordinary signed export menu and recover in a new process."""
        import export_locations
        import export_recovery
        import signed_delivery_files
        import work_repository as wr
        from threading import Event
        from unittest.mock import patch
        from PySide6.QtWidgets import QComboBox, QTableWidget, QToolButton
        folder = self.root/'签发'
        folder.mkdir(exist_ok=True)
        page=self.goto('return')
        self.group(page,'all')
        page.warehouse_filter.setCurrentText('河北仓')
        self.settle()
        page.select_page(False)
        page.select_page(True)
        selected = page.action_heads()
        assert len(selected)==1
        head=selected[0]
        def facts():
            with closing(wr.read_connection(self.path)) as db:
                events = [wr.loads(detail) for detail, in db.execute("SELECT detail FROM normal_events WHERE action='带号导出'")]
                return dict(events=events, revisions=db.execute("SELECT count(*) FROM normal_revisions").fetchone()[0])
        def menu(label, action):
            tool=next(x for x in page.findChildren(QToolButton) if x.text()==label and x.isVisible())
            popup=tool.menu()
            popup.popup(tool.mapToGlobal(tool.rect().bottomLeft()))
            self.until(popup.isVisible)
            self.shot('菜单-'+label,popup)
            choice=next(a for a in popup.actions() if a.text()==action)
            assert choice.isEnabled()
            QTest.mouseClick(popup, Qt.MouseButton.LeftButton, pos=popup.actionGeometry(choice).center())
        def run_action(fn, controller):
            active=[True]
            errors=[]
            deadline=monotonic()+18
            def tick():
                if not active[0]:return
                QTimer.singleShot(80,page,tick)
                widget=self.app.activeModalWidget()
                if not widget:return
                try:
                    if monotonic()>deadline:raise TimeoutError((widget.windowTitle(),widget.objectName()))
                    if errors:widget.reject()
                    else:controller(widget)
                except Exception:
                    errors.append(traceback.format_exc())
                    widget.reject()
            QTimer.singleShot(50,page,tick)
            try:fn()
            finally:active[0]=False
            if errors:raise AssertionError(errors[0])
        progress=self.root/'已发布未登记.json'
        if not progress.exists():
            before=facts()
            self.log('选择原签发仓单',head=head['number'],before=before)
            self.shot('01-仅勾选河北')
            def stop(db,item,task):
                filename=Path(item['path'])
                assert filename.parent.resolve()==folder and item['head']['number']==head['number']
                message=dict(task=task,sha256=item['sha256'],path=str(filename),head=head['number'],before=before,
                             pid=os.getpid(),published=time())
                assert db.in_transaction and hashlib.sha256(filename.read_bytes()).hexdigest()==item['sha256']
                tmp=progress.with_suffix('.tmp')
                tmp.write_text(json.dumps(message,ensure_ascii=False),'utf8')
                tmp.replace(progress)
                # Only the separate, isolated QA launcher can stop its own process.
                Event().wait(20)
                raise TimeoutError('故障注入控制端未在规定时间停止独立验收进程')
            def answer(d):
                if isinstance(d,QMessageBox):
                    assert d.windowTitle()=='导出签发单' and head['number'] in d.text(),d.text()
                    self.shot('02-确认导出',d)
                    d.button(QMessageBox.StandardButton.Yes).click()
            with patch.object(signed_delivery_files,'log_once',stop), patch.object(
                    export_locations,'initial_directory',return_value=str(folder)):
                run_action(lambda:menu('导出','导出原签发单'),answer)
            raise AssertionError('没有到达导出中断位置')
        prior=json.loads(progress.read_text('utf8'))
        target=Path(prior['path'])
        assert prior['pid']!=os.getpid() and target.parent.resolve()==folder and facts()==prior['before']
        task=prior['task']
        original_hash=hashlib.sha256(target.read_bytes()).hexdigest()
        edited=self.case=='edited_file'
        assert (original_hash!=prior['sha256'])==edited
        self.log('重开核实原任务',new_pid=os.getpid(),original=prior,original_hash=original_hash)
        action='export' if edited else 'record'
        assert export_recovery.inspect(self.path,task)['items'][0]['action']==action
        steps=[]
        def handle(d):
            if d.objectName()=='lifecycleRecovery':
                if steps:
                    d.accept()
                else:
                    steps.append('恢复原操作')
                    self.click(self.button(d,'签发与导出原任务恢复'))
            elif d.windowTitle()=='导出任务与恢复':
                table=d.findChild(QTableWidget)
                if steps[-1]=='恢复原操作':
                    box=d.findChild(QComboBox)
                    idx=box.findData(task)
                    assert idx>=0
                    box.setCurrentIndex(idx)
                    steps.append('核对所选任务')
                    self.click(self.button(d,'核对所选任务'))
                elif steps[-1] in ('核对所选任务','取消保存'):
                    assert table.rowCount()==1 and table.item(0,0).checkState()==Qt.CheckState.Checked
                    assert table.item(0,3).text()==('补导出至新目录' if edited else '只补导出记录')
                    self.shot('03-核实发布证据',d)
                    if steps[-1]=='核对所选任务':
                        with patch.object(export_locations,'directory',return_value=''):
                            self.click(self.button(d,'按勾选项恢复'))
                        assert facts()==prior['before']
                        steps.append('取消保存')
                    else:
                        steps.append('按勾选项恢复')
                        with patch.object(export_locations,'directory',return_value=str(self.root)):
                            self.click(self.button(d,'按勾选项恢复'))
                else:
                    self.shot('05-查看恢复结果',d)
                    d.accept()
            elif d.windowTitle().startswith('恢复结果'):
                self.shot('04-恢复清单',d)
                steps.append('查看恢复文件')
                d.accept()
            elif isinstance(d,QMessageBox):
                raise AssertionError(d.text())
        run_action(lambda:menu('作业','恢复并继续原操作'),handle)
        after=facts()
        assert steps and steps[-1]=='查看恢复文件',steps
        assert after['revisions']==prior['before']['revisions']
        assert hashlib.sha256(target.read_bytes()).hexdigest()==original_hash
        assert len(after['events'])==len(prior['before']['events'])+1
        event=after['events'][-1]
        assert event['child_number']==prior['head']
        if edited:
            assert Path(event['path']).resolve()!=target and Path(event['path']).exists()
        else:
            assert event['export_task']==task and event['sha256']==original_hash
            assert export_recovery.inspect(self.path,task)['items'][0]['action']=='keep'
        assert hashlib.sha256(Path(event['path']).read_bytes()).hexdigest()==event['sha256']
        self.log('签发导出恢复核完',steps=steps,after=after,changed=edited,original_retained=True,
                 total_xlsx=len(list(folder.glob('*.xlsx'))),receipt=export_recovery.load(self.path,task)['id'])

    def scheduled_yield(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from types import SimpleNamespace
        from unittest.mock import patch
        from catalog_sync_session import SessionOwner
        from scheduled_platforms import Platforms
        import jst_fulfillment as payments
        import jst_fulfillment_round as rounds

        self.goto('payment')
        sd, hb = '山东仓', '河北仓'
        keys = [self.spec['online'][wh] for wh in (sd, hb)]
        started, release, waiting, cancel = (Event() for _ in range(4))
        calls, messages, adopted = [], [], []
        base = monotonic()

        class Client:
            running = True
            error = None

            def __init__(self, *args):
                pass

            def start(self):
                return dict(warehouse_slots=True, background_payment_slot=True)

            def request(self, action, **kw):
                if action == 'session.release':
                    return {'idle': True}
                wh, = kw['scope']
                calls.append([round(monotonic()-base, 4), action, wh, kw['lease_id'],
                              kw.get('operation_id') or kw.get('spec', {}).get('online')])
                if action == 'order.payment_detail':
                    assert kw['spec']['warehouse'] == wh
                    started.set()
                    assert release.wait(20)
                    return {'state': 'READY', 'online': kw['spec']['online']}
                if action == 'sync.start':
                    assert kw['items'][0]['warehouse'] == wh
                    return {'batch_id': wh}
                if action == 'sync.status':
                    assert kw['batch_id'] == wh
                    item = {'account': {'warehouse': wh}, 'stage': 'SUCCESS'}
                    return dict(active=None, running=False, batches=[{'items': [item]}])
                raise AssertionError(action)

        native_read = payments.pull_order_payment
        def read(path, originals, browser, progress, stop):
            key, = originals
            spec = dict(warehouse=(sd, hb)[keys.index(key)], online=key)
            if key!=keys[0] or not self.spec.get('sd_timeout'):
                return [browser.request('payment_detail', spec=spec, retained_only=True)]
            def timeout(action, order, **kw):
                assert action=='payment_detail' and order['online']==key
                browser.request('payment_detail',spec=spec,retained_only=True)
                raise payments.automatic.PlatformCheck('隔离山东原单明细超时',code='READ_TIMEOUT')
            with patch.object(browser,'action',timeout):
                return native_read(path,originals,browser,progress,stop)

        def progress(*args):
            messages.append(list(map(str, args)))
            if any('等待' in str(v) for v in args):
                waiting.set()

        def adopt(runner, item, *args):
            wh = item['account']['warehouse']
            adopted.append(wh)
            return wh

        owner = SessionOwner(self.root/'isolated-session', Client,
                             SimpleNamespace(warehouse_slots=lambda: 2, check=lambda: 'normal'))
        owner.start()
        run = {'external': {}}
        repo = SimpleNamespace(get=lambda *_: run, value=lambda *_: None, change=lambda *a, **kw: run.update(kw))
        runner = SimpleNamespace(repo=repo, rid='schedule-test', epoch=1, progress=progress, update=progress)
        platforms = Platforms(self.root, self.path, None, owner, cancel)
        platforms._adopt_catalog = adopt
        basis = {'warehouses': [sd, hb], 'catalog_digests': {sd: None, hb: None}}
        now = int(time()*1000) + 2*rounds.INTERVAL_MS
        with (patch.object(rounds, 'now_ms', return_value=now) as clock,
              patch.object(rounds.jobs, 'due_payment_locks', return_value=[]),
              patch.object(rounds.jobs, 'due_order_payment', return_value=keys),
              patch.object(payments, 'pull_order_payment', read)):
            deadline, pending = rounds.current(self.path)
            assert deadline-now == 43200000 and list(dict(pending)) == keys
            with ThreadPoolExecutor(2) as pool:
                try:
                    bg = pool.submit(payments.read_background_round, self.path, keys, owner, deadline,
                                     False, progress, cancel)
                    self.until(lambda: started.is_set() or bg.done(), '等待原单查询', 6)
                    if bg.done():
                        raise AssertionError(bg.result())
                    main = pool.submit(platforms.catalogs, runner, basis)
                    self.until(lambda: waiting.is_set() or main.done(), '等待同仓让位', 6)
                    assert adopted == [hb] and owner.scheduled_waiting and not main.done(), (calls, messages)
                    self.goto('operations')
                    self.goto('payment')
                    self.shot('01-山东回查中河北已取数')
                    self.log('定时补货等待山东原单结束，河北先完成；窗口可切换',
                             calls=calls[:], adopted=adopted[:], messages=messages[:], deadline=deadline)
                finally:
                    release.set()
                first = bg.result(timeout=6)
                assert main.result(timeout=6) == {sd: sd, hb: hb}, (run, messages)
            assert [v['online'] for v in first] == keys[:1] and adopted == [hb, sd]
            if self.spec.get('sd_timeout'):
                assert first[0]['state']=='RETRY_PAYMENT_READ' and first[0]['timed_out']
                assert '隔离山东原单明细超时' in first[0]['message']
                import sqlite3
                from contextlib import closing
                with closing(sqlite3.connect(self.path.as_uri()+'?mode=ro',uri=True)) as db:
                    assert db.execute('pragma quick_check').fetchone()==('ok',)
                    assert db.execute('select count(*) from jst_auto_orders where online=?',(keys[0],)).fetchone()==(1,)
                self.log('山东保存重查状态并按原单保留，独立河北未等待',item=first[0])
            for _ in range(3):
                same, pending = rounds.current(self.path)
                assert same == deadline and list(dict(pending)) == keys[1:]
            second = payments.read_background_round(self.path, keys, owner, deadline, False, progress, cancel)
            assert [v['online'] for v in second] == keys[1:]
            assert not payments.read_background_round(self.path, keys, owner, deadline, False, progress, cancel)
            clock.return_value = deadline-1
            assert rounds.current(self.path) == (deadline, [])
            clock.return_value = deadline
            next_deadline, next_pending = rounds.current(self.path)
            assert next_deadline-deadline == 43200000 and list(dict(next_pending)) == keys
            assert not owner.scheduled_waiting and not owner.lease
            assert [(a, w) for _, a, w, *_ in calls if a != 'sync.status'] == [
                ('order.payment_detail', sd), ('sync.start', hb), ('sync.start', sd), ('order.payment_detail', hb)]
            assert all(run['external']['catalog_operations'][w] == op for _, a, w, _, op in calls if a == 'sync.start')
            self.log('定时两仓取得原任务回执；后台只补余单；模拟时钟12小时整才开启下一轮',
                     calls=calls, messages=messages, deadline=deadline, next_deadline=next_deadline,
                     first=first, second=second, adopted=adopted, operations=run['external'], live_calls=0)

    def purchase_scope(self):
        from aoxiang_workflow_ui import prepare_selected, QueueDialog
        from aoxiang_preview_ui import PreviewScope
        from aoxiang_preview_scope import inspect_scope
        center = self.win.production_tasks
        manager = self.win.aoxiang_workflows
        store = manager.store
        hb, sd = (self.spec['heads'][k] for k in ('河北仓','山东仓'))
        # Keep AX in this work directory, record durable registrations, never launch a platform client.
        assert Path(store.folder).resolve()==self.root/'settings/aoxiang'
        manager.tick = lambda: None
        manager.stopping = False
        manager.ensure_owner()
        page = self.goto('payment')
        scopes = []
        def stage(head):
            view = prepare_selected(page, self.win, [head])
            assert isinstance(view, PreviewScope)
            self.until(lambda: not view.busy and view.table.rowCount()==1,'读取单仓付款')
            assert view.prepare_btn.isEnabled(), view.table.item(0,4).text()
            self.click(view.prepare_btn)
            self.until(lambda: not view.busy and view.created_job,'登记原预览')
            job = view.created_job
            before = len(store.list())
            view.prepare()
            self.tick(100)
            assert not view.busy and len(store.list())==before and len(job['items'])==1
            package = self.spec['packages'][head['warehouse']]
            summary = dict(quantity='1',amount='1.30',rounding_delta='0.00',sku_count='1')
            plan = json.loads(Path(package['plan_file']).read_text('utf8'))
            summary.update(quantity=plan['total_quantity'], amount=plan['total_amount'],
                           sku_count=str(len(plan['rows'])), payment_amount=plan['total_amount'])
            store.update(job['id'],state='READY',position=0,changes={
                'state':'PREPARED','package':package,'summary':summary})
            self.log('登记后原范围', warehouse=head['warehouse'], number=head['number'],
                     batch=job['id'], action_text=view.table.item(0,4).text(),
                     next_step=view.note.text(), count=len(store.list()))
            scopes.append(view)
            return job['id']

        first = stage(hb)
        self.shot('01-范围与原预览', scopes[0])
        second = stage(sd)
        first_view = manager.open_queue(first, guided=True)
        assert first_view.current['id']==first
        self.click(first_view.clear_checks_btn)
        first_view.jobs.setCurrentIndex(first_view.jobs.findData(second))
        self.until(lambda: first_view.current['id']==second, '手动查看另一批')
        self.click(first_view.select_all_btn)
        reopened = manager.open_queue(first, guided=True)
        vanished = manager.open_queue('qa-absent-previous-batch')
        self.log('复核同窗切批后点原待办及已移除批次',
                 expected=first, other=second, returned=reopened.id,
                 displayed=(reopened.current or {}).get('id'), missing=(vanished.current or {}).get('id'),
                 missing_message=vanished.summary.text(), former_checks=first_view.checked_uploads())
        self.shot('02-不存在的原任务',vanished)
        assert vanished.current is None and not vanished.upload_btn.isEnabled() and not vanished.table.rowCount()
        assert reopened is not first_view and reopened.id==first and reopened.current['id']==first
        assert first_view.checked_uploads()==[0] and first_view.id==second
        assert '已登记' in scopes[0].table.item(0,4).text()
        assert scopes[0].continue_btn.isVisible() and not scopes[0].prepare_btn.isVisible()
        vanished.reject()
        self.click(scopes[0].continue_btn)
        self.tick(120)
        assert reopened.checked_uploads()==[0] and reopened.current['items'][0]['key']==hb['number']
        self.shot('03-返回河北原单',reopened)
        self.click(reopened.clear_checks_btn)
        manager.open_queue(first, guided=True)
        assert not reopened.checked_uploads() and not reopened.upload_btn.isEnabled()
        self.click(reopened.select_all_btn)
        self.click(reopened.upload_btn)
        self.until(lambda: not reopened.authorizing and reopened.current and reopened.current['kind']=='upload',
                   '只登记一张勾选预览上传')
        upload = reopened.current
        assert len(upload['items'])==1 and upload['items'][0]['key']==hb['number']
        # Guided full-batch success accepts and disposes its preview. Inspect
        # that exact registered task via the normal workbench on return.
        reopened=manager.open_queue(upload['id'])
        self.until(lambda:reopened.isVisible() and reopened.id==upload['id'] and
                   reopened.current and reopened.current['id']==upload['id'],'返回原登记批次')
        assert not reopened.upload_btn.isEnabled()
        reopened.upload()
        self.tick(100)
        assert len(store.list())==3
        order='PO209901010000000001'
        store.update(upload['id'],state='COMPLETED',position=0,changes={'state':'BOUND',
                     'result':{'binding':{'orderId':order,'status':'待提交'}}})
        reopened.refresh()
        assert not reopened.table.isColumnHidden(6) and reopened.table.item(0,6).text()==order
        assert reopened.table.cellWidget(0,8).text()=='刷新原单状态'
        assert not reopened.upload_btn.isEnabled()
        self.shot('04-已关联直接见原号',reopened)
        self.click(scopes[0].reload_btn)
        self.until(lambda: not scopes[0].busy, '回看原采购')
        result = inspect_scope(self.path,store.folder,[hb,sd])
        assert result[0]['order_id']==order and result[1]['state']=='original'
        assert not scopes[0].prepare_btn.isEnabled()
        self.click(scopes[0].table.cellWidget(0,5))
        assert reopened.current['id']==upload['id']
        self.log('同一授权只登记一次，回查显示待提交采购', linked=order, hb=hb['number'], sd=sd['number'],
                 authorized_batches=sum(j['kind']=='upload' for j in store.list()),
                 external_submissions=0,query_platform=0,other_batch=store.get(second)['state'])
        assert store.get(second)['state']=='READY' and not store.authorized_keys(second)
        historic=manager.open_queue(first)
        assert historic.id==first and not historic.checked_uploads()
        assert '尚未上传' not in historic.jobs.currentText()
        assert '已转上传批次 1 张' in historic.summary.text() and not historic.upload_btn.isVisible()
        self.shot('05-原预览只查上传进度',historic)
        jump=historic.table.cellWidget(0,8)
        assert jump.text()=='查看原上传批次'
        reopened.hide()
        self.click(jump)
        self.until(lambda:reopened.isVisible() and reopened.id==upload['id'],'从原预览定位历史上传批次')
        assert reopened.table.item(0,6).text()==order and not reopened.checked_uploads()
        for d in list(center.views.values()):
            if isinstance(d,(QueueDialog,PreviewScope)):
                d.hide()
        page.search.setText(hb['number'])
        self.group(page,'payment_check')
        from PySide6.QtWidgets import QComboBox
        values=[]
        def choose_all():
            form=self.app.activeModalWidget()
            if not form:
                QTimer.singleShot(60,choose_all)
                return
            combo=form.findChild(QComboBox,'stageScope')
            if combo is None:
                form.reject()
                return
            values.append(combo.currentData())
            combo.setCurrentIndex(combo.findData('all'))
            self.shot('06a-高级筛选和左侧一致',form)
            self.button(form,'应用').click()
        QTimer.singleShot(100,choose_all)
        self.click(self.button(page,'高级筛选'))
        self.settle()
        assert values==['payment_check'] and page.layout_bridge.group_key()=='all'
        assert page.search.text()==hb['number']
        head,=page.records
        info=head.get('purchase_history')
        self.log('当前付款视图核对旧上传依据',status=head['status'],history=info,next=head.get('next'),
                 next_button=page.layout_bridge.next_btn.text(),note=head['note'])
        assert info=={'order_id':order,'batch':upload['id']} and head['next']=='payment'
        assert page.layout_bridge.next_btn.text()=='查看原上传批次'
        self.shot('06-留有原号待核的仓单')
        self.click(page.layout_bridge.next_btn)
        self.until(lambda:reopened.isVisible() and reopened.id==upload['id'],'从原单直接查看保留的采购号')
        assert len(store.list())==3 and reopened.table.item(0,6).text()==order
        self.log('已回到同一采购，未新增上传',order=order, external_submissions=0)
        for d in list(center.views.values()):
            if isinstance(d,(QueueDialog,PreviewScope)):
                d.reject()
        assert '本批上传回执' in reopened.summary.text()
        self.click(self.win.top_nav[0])
        home = self.win.home_console
        self.until(lambda: not home.tasks.busy, '等待首页空闲')
        home.tasks.refresh()
        self.until(lambda: not home.tasks.busy and home.tasks.data, '刷新待核仓单')
        home.refresh_live()
        alerts = home.tasks.data['groups']['attention']
        hits = [h for h in alerts if h['number']==hb['number']]
        assert len(hits)==1 and hits[0].get('purchase_history')==info
        rows = [r for r in home.exceptions.rows[0] if r['target']=='attention']
        assert len(rows)==1 and rows[0]['scope']==f'{len(alerts)} 张仓单'
        self.log('首页异常中心与订单跟踪同一张原采购，未重复计数', purchase=info,
                 number=hb['number'], occurrences=len(hits), scope=rows[0]['scope'])
        self.shot('07-异常中心保留原采购')
        manager.stopping=True

    def save_window(self):
        """Terminate the actual GUI process at either side of the business commit."""
        from threading import Event
        import lifecycle_recovery as recovery
        from lifecycle_recovery_ui import RecoveryDialog
        import lifecycle_store
        from unittest.mock import patch
        marker=self.root/'提交中断.json'
        subset=marker.exists() and self.case in ('save_subset','read_subset')
        interrupted_before=self.case in ('save_before','save_subset')
        page=self.goto('return')
        self.group(page,'all')
        page.select_page(False)
        if subset:
            page.warehouse_filter.setCurrentText('河北仓')
            self.settle()
        page.select_page(True)
        assert len(page.action_heads())==(1 if subset else 2)
        if subset:
            assert [h['warehouse'] for h in page.action_heads()]==['河北仓']
        dialog=self.import_window(page)
        if not marker.exists():
            self.preview_returns(dialog,'双仓回传.xlsx')
            assert len(dialog.plan['plans'])==2
            self.shot('01-确认双仓回传',dialog)
            def freeze(name):
                checkpoint,=recovery.directory(self.path).glob('*.json')
                data=json.loads(checkpoint.read_text('utf-8'))
                assert data['state']=='prepared'
                message=dict(phase=name,pid=os.getpid(),op=data['id'],entries=data['entries'])
                partial=marker.with_suffix('.tmp')
                partial.write_text(json.dumps(message,ensure_ascii=False,indent=2),'utf-8')
                partial.replace(marker)
                Event().wait(40)
                raise AssertionError('隔离中断未执行')
            add=lifecycle_store.insert_version
            publish=recovery._publish
            def before(db,*args):
                result=add(db,*args)
                assert db.in_transaction and db.execute("SELECT count(*) FROM lifecycle_versions").fetchone()==(1,)
                freeze('已写首仓，整批提交前')
                return result
            def after(path,value):
                if value['state']=='completed':
                    freeze('整批提交后，保存回执前')
                return publish(path,value)
            point=patch.object(lifecycle_store,'insert_version',before) if interrupted_before else patch.object(recovery,'_publish',after)
            with point:
                self.click(dialog.review.save)
            raise AssertionError('隔离未能停在目标边界')
        info=json.loads(marker.read_text('utf-8'))
        assert info['pid']!=os.getpid()
        expected='retry' if interrupted_before else 'completed'
        def inspect():
            with closing(sqlite3.connect(self.path.as_uri()+'?mode=ro',uri=True)) as db:
                assert db.execute('PRAGMA quick_check').fetchall()==[('ok',)]
                if not lifecycle_store.exists(db):
                    return [],[],0
                versions=db.execute("SELECT warehouse,stage,version,digest FROM lifecycle_versions ORDER BY warehouse").fetchall()
                events=db.execute("SELECT warehouse,version,action FROM lifecycle_events WHERE action='确认完整单据' ORDER BY warehouse").fetchall()
                return versions,events,db.execute("SELECT count(*) FROM lifecycle_files").fetchone()[0]
        initial=inspect()
        self.log('中断后重开',op=info['op'],interruption=info['phase'],first_pid=info['pid'],reopened_pid=os.getpid(),business=initial)
        assert len(initial[0])==len(initial[1])==(0 if expected=='retry' else 2)
        result={}
        def drive():
            view=self.app.activeModalWidget()
            if not isinstance(view,RecoveryDialog):
                if isinstance(view,QMessageBox):
                    result['message']=view.text()
                    view.reject()
                else:
                    QTimer.singleShot(40,drive)
                return
            try:
                assert view.choices.currentData()==info['op']
                self.shot('02-恢复原任务',view)
                result['button']=view.go.text()
                assert view.table.rowCount()==2
                if subset and interrupted_before:
                    result['scope']=[(view.table.item(i,0).text(),view.table.item(i,2).text()) for i in range(2)]
                    assert any(k=='范围外' and '山东仓' in number for k,number in result['scope'])
                    assert view.scope_ack.isVisible() and not view.go.isEnabled() and not view.scope_ack.isChecked()
                    assert inspect()==initial
                    self.click(view.scope_ack)
                    assert view.go.isEnabled()
                    self.click(view.check)
                    assert not view.scope_ack.isChecked() and not view.go.isEnabled() and inspect()==initial
                    self.click(view.scope_ack)
                    assert view.go.text()=='恢复原任务全部 2 份'
                    result['full_batch_reconfirmed']=True
                    self.shot('02b-明示同意原任务两仓',view)
                else:
                    assert not view.scope_ack.isVisible() and view.go.isEnabled()
                    assert view.go.text()==('恢复原内容并继续保存' if expected=='retry' else '使用已保存结果')
                self.click(view.go)
                assert view.receipt and len(view.receipt)==(1 if subset and not interrupted_before else 2), view.note.text()
                if subset and not interrupted_before:
                    assert view.receipt[0]['head']['warehouse']=='河北仓'
                assert view.choices.currentText().endswith('已核实保存')
                assert not view.choices.isEnabled() and not view.scope_ack.isVisible()
                assert view.go.text()=='完成并返回'
                result['message']=view.note.text()
                result['receipt']=view.receipt
                self.shot('03-原范围完成',view)
                self.click(view.go)
                result['returned']=not view.isVisible()
            except BaseException:
                result['error']=traceback.format_exc()
                view.reject()
        QTimer.singleShot(50,drive)
        self.click(self.button(dialog,'恢复上次保存并继续'))
        self.until(lambda:bool(result),'恢复窗口')
        assert result.get('receipt') and result.get('returned') and not result.get('error'),result
        assert dialog.receipt==result['receipt']
        final=inspect()
        self.log('按原编号恢复',op=info['op'],business=final,recovery=expected,result=result)
        assert len(final[0])==len(final[1])==2 and final[2]==1
        assert sorted(final[0])==sorted((e['head']['warehouse'],'return',1,e['digest']) for e in info['entries'])
        if expected=='completed':
            assert initial==final
        assert recovery.inspect(self.path,info['op'])['action']=='completed'
        assert [p.stem for p in recovery.directory(self.path).glob('*.json')]==[info['op']]

    def import_window(self,page):
        from lifecycle_batch_ui import BatchImport
        self.click(page.primary_actions[0])
        def windows():
            return [v for v in self.win.production_tasks.views.values() if isinstance(v,BatchImport) and v.isVisible()]
        self.until(windows,'导入窗口')
        dlg,=windows()
        return dlg

    def preview_returns(self,dlg,name):
        dlg.add_paths([str(self.root/name)])
        self.until(lambda:not dlg.busy,'读取文件')
        assert dlg.read_ready and not dlg.issues,dlg.issues
        self.click(dlg.preview_btn)
        self.until(lambda:not dlg.busy,'核对数量')
        assert dlg.pages.currentIndex()==1,dlg.note.text()
        if dlg.review.complete.isVisible() and not dlg.review.complete.isChecked():
            self.click(dlg.review.complete)
        if dlg.review.extra_ack.isVisible() and not dlg.review.extra_ack.isChecked():
            assert not dlg.review.save.isEnabled(), '必须先核准清单外的明细'
            self.click(dlg.review.extra_ack)
        assert dlg.review.save.isEnabled(), (dlg.review.complete.isChecked(), dlg.review.extra_ack.isChecked())

    def return_evidence(self):
        import order_lifecycle as lc
        def preview(page,name):
            page.select_page(False)
            page.warehouse_filter.setCurrentText('河北仓')
            self.settle()
            page.select_page(True)
            assert [h['warehouse'] for h in page.action_heads()]==['河北仓']
            dlg=self.import_window(page)
            self.preview_returns(dlg,name)
            return dlg
        page=self.goto('return')
        self.group(page,'all')
        extra=preview(page,'清单外.xlsx')
        assert extra.plan['plans'][0]['payload']['extra']==['9999'] and extra.review.extra_ack.isVisible()
        extra.review.extra_ack.click()
        assert not extra.review.save.isEnabled()
        self.shot('01-清单外须核实',extra)
        extra.reject()
        self.tick(100)
        self.settle()
        heads={h['warehouse']:h for h in lc.current_targets(self.path)}
        with closing(sqlite3.connect(self.path)) as db:
            assert not any(lc.current(db,h,'return') for h in heads.values())
        saved=None
        for n in range(2):
            dlg=preview(page,'三种零.xlsx')
            self.shot('02-完整回传核对' if not n else '03-重复文件',dlg)
            self.click(dlg.review.save)
            self.until(lambda:not dlg.busy and not dlg.isVisible(),'保存回传')
            assert len(dlg.receipt)==1 and bool(dlg.receipt[0]['changed'])==(not n)
            self.tick()
            self.settle()
            with closing(sqlite3.connect(self.path)) as db:
                doc=lc.current(db,heads['河北仓'],'return')
                assert doc and doc['version']==1 and not lc.current(db,heads['山东仓'],'return')
                if saved is not None:
                    assert doc==saved
                saved=doc
                quantities={row['sku']:[row['quantity_origin'],row['base_quantity']] for row in doc['payload']['rows']}
                assert quantities=={'0001':['blank','0'],'0003':['zero','0'],'0004':['missing','0']},quantities
                assert db.execute("SELECT count(*) FROM lifecycle_events WHERE stage='return' AND action='确认完整单据'").fetchone()==(1,)
                self.log('回传结果',count=n+1,version=doc['version'],changed=dlg.receipt[0]['changed'],digest=doc['digest'],
                         quantity=quantities,extra_requires_ack=True,unreturned='山东仓')
        handoff=page.layout_bridge.next_scope
        flags={'after_return':handoff.isVisible() and handoff.isEnabled()}
        self.log('零回传保存后',next_enabled=flags['after_return'],next_text=handoff.text())
        self.shot('04-无需继续运营',self.win)
        stage=self.goto(None)
        self.group(stage,'all')
        before={h['warehouse']:h['status'] for h in stage.records}
        assert before=={'河北仓':'已结束','山东仓':'待回传'},before
        self.shot('05-未回与无需求分开',self.win)
        page=self.goto('return')
        self.group(page,'all')
        positive=preview(page,'回传改正.xlsx')
        self.click(positive.review.save)
        self.until(lambda:not positive.busy and not positive.isVisible(),'更正回传')
        self.tick(180)
        self.settle()
        self.log('零回传更正为正数',version=positive.receipt[0]['version'],
                 next_enabled=handoff.isVisible() and handoff.isEnabled())
        assert positive.receipt[0]['version']==2
        page=self.goto('operations')
        self.group(page,'all')
        zero=preview(page,'运营零.xlsx')
        assert zero.plan['plans'][0]['stage']=='operations'
        self.shot('06-运营签发数量清零',zero)
        self.click(zero.review.save)
        self.until(lambda:not zero.busy and not zero.isVisible(),'零需求运营签发')
        self.tick(460)
        self.settle()
        handoff=page.layout_bridge.next_scope
        flags.update(after_operations=handoff.isVisible() and handoff.isEnabled(),
                     inventory=bool(self.report['simulated_reads']),
                     pending=bool(self.win.production_tasks.allocation_pending))
        self.shot('07-运营签发后',self.win)
        self.log('运营签发为零后',next_text=handoff.text(),**flags)
        page=self.goto(None)
        self.group(page,'all')
        self.shot('08-运营零结束',self.win)
        rows={h['warehouse']:h for h in page.records}
        state={wh:{k:h.get(k) for k in ('number','next','status','supply_end','note','present','gid')} for wh,h in rows.items()}
        self.log('运营签发后差异',orders=state)
        assert rows['山东仓']['next']=='return' and not rows['山东仓']['present']['return']
        assert rows['河北仓']['next'] is None and rows['河北仓']['status']=='已结束',state
        assert '无可供' not in (rows['河北仓'].get('note') or '')
        assert not any(flags.values()) and not rows['河北仓'].get('gid'),flags

    def two_windows(self):
        """Two visible editors of the same warehouse, conflicting quantities."""
        from lifecycle_batch_ui import BatchImport
        from threading import Event
        from unittest.mock import patch
        import order_lifecycle as lc
        import lifecycle_recovery as recovery
        page=self.goto('return')
        self.group(page,'all')
        page.select_page(False)
        first=self.import_window(page)
        self.preview_returns(first,'单仓更正.xlsx')
        assert len(first.plan['plans'])==1
        self.win.raise_()
        page.select_page(False)
        page.warehouse_filter.setCurrentText('河北仓')
        self.settle()
        page.select_page(True)
        self.click(page.primary_actions[0])
        second,=[w for w in self.win.production_tasks.views.values() if w is not first and isinstance(w,BatchImport) and w.isVisible()]
        self.preview_returns(second,'单仓旧版.xlsx')
        left,right=(d.plan['plans'][0] for d in (first,second))
        assert left['head']['number']==right['head']['number']=='BH-T-ZC-HB'
        assert left['expected']==right['expected'] and left['digest']!=right['digest']
        self.shot('01-新需求9',first)
        self.shot('02-另一窗口旧需求11',second)
        events=[]
        worker=lc._commit
        gate=Event()
        def overlap(path,plan,*args,**kw):
            if plan['plans'][0]['digest']==left['digest']:
                gate.wait(3)
            return worker(path,plan,*args,**kw)
        guard=QTimer(self.win)
        def watch():
            active=self.app.activeModalWidget()
            if isinstance(active,QMessageBox):
                events.append(dict(message=active.text(),detail=active.informativeText() or active.detailedText()))
                self.shot('03-拦截原因',active)
                active.reject()
        guard.timeout.connect(watch)
        guard.start(85)
        def other():
            events.append(dict(overlap=bool(first.busy),second_time=time()))
            gate.set()
            self.click(second.review.save)
        QTimer.singleShot(80,self.win,other)
        try:
            with patch.object(lc,'_commit',overlap):
                self.click(first.review.save)
                self.until(lambda:events and not first.busy and not second.busy,'双窗确认退出')
        finally:
            guard.stop()
        assert events[0].get('overlap') and first.receipt and not second.receipt,events
        assert second.isVisible()
        self.shot('04-旧窗口保留更正',second)
        reason=second.selection_note.toPlainText()
        with closing(sqlite3.connect(self.path)) as db:
            saved=lc.current(db,left['head'],'return')
            versions=db.execute('SELECT warehouse,version FROM lifecycle_versions').fetchall()
            posts=db.execute("SELECT warehouse,version FROM lifecycle_events WHERE action='确认完整单据'").fetchall()
        statuses={p.stem:recovery.inspect(self.path,p.stem)['action'] for p in recovery.directory(self.path).glob('*.json')}
        self.log('双窗同仓确认',observed=events,reason=reason,versions=versions,events=posts,
                 operations=statuses,quantity=saved['payload']['rows'][0]['base_quantity'])
        assert saved['digest']==left['digest'] and saved['payload']['rows'][0]['base_quantity']=='9'
        assert versions==posts==[('河北仓',1)] and sorted(statuses.values())==['completed','review']
        assert '刷新原仓单并核对' in reason and 'BH-T-ZC-HB' in reason,reason
        assert second.preview_btn.text()=='刷新原仓单并核对'
        assert second.preview_btn.isEnabled()
        self.click(second.preview_btn)
        self.until(lambda:not second.busy,'重新比较最新版本')
        assert second.plan['plans'][0]['expected']==1 and not second.review.save.isEnabled(), (
            second.pages.currentIndex(),second.note.text(),second.plan['plans'][0]['expected'],second.review.save.isEnabled())
        self.shot('05-重新比较不自动保存',second)
        self.log('重新核对未自动保存',expected=1)
        second.reject()

    def mixed_zero(self):
        import daily_batch, business_flow
        center=self.win.production_tasks
        def save(stage,fname,wh=None):
            page=self.goto(stage)
            self.group(page,'all')
            page.select_page(False)
            if wh:
                page.warehouse_filter.setCurrentText(wh)
            else:
                page.warehouse_filter.setCurrentIndex(0)
            self.settle()
            page.select_page(True)
            assert len(page.action_heads())==(1 if wh else 2)
            dlg=self.import_window(page)
            self.preview_returns(dlg,fname)
            assert all(p['stage']==stage for p in dlg.plan['plans'])
            self.click(dlg.review.save)
            self.until(lambda:not dlg.busy and not dlg.isVisible(),'回执')
            self.tick(360)
            self.settle()
            self.log('回执',stage=stage,file=fname,
                     items=[[r['number'],r['version'],r['changed'],bool(r.get('no_demand'))] for r in dlg.receipt],
                     pending=[list(ref) for ref in center.allocation_pending])
            return page
        def pending():
            rows=daily_batch.project(self.path,self.root/'temp/qa-brief.sqlite3',{'platform_tracking':True})
            states={r['warehouse']:[r['number'],r['status'],r.get('gid')] for r in rows}
            offered=[h['warehouse'] for h in business_flow.home_projection(rows,[])['production']['allocation']
                     if (h['oid'],h['warehouse']) not in center.allocation_pending]
            self.log('可继续仓单',orders=states,available=offered)
            return states,offered
        save('return','双仓回传.xlsx')
        both=save('operations','双仓回传.xlsx')
        initial=dict(center.allocation_pending)
        assert len(initial)==2 and len(set(initial.values()))==1
        key=next(iter(initial.values()))
        assert key in center.views and key in center.allocation_routes
        self.shot('01-原双仓运营签发',self.win)
        reads=len(self.report['simulated_reads'])
        only=save('operations','仅河北清零.xlsx','河北仓')
        self.shot('02-取消河北需求',self.win)
        assert not only.layout_bridge.next_scope.isVisible()
        assert not center.allocation_pending and key not in center.decisions and key not in center.allocation_routes
        assert len(self.report['simulated_reads'])==reads
        if key in center.views:
            assert not center.views[key].generate_btn.isEnabled()
        states,available=pending()
        assert available==['山东仓'] and states['河北仓'][1]=='已结束' and states['山东仓'][1]=='待分配'
        self.goto(None)
        self.shot('03-山东可继续河北已结束',self.win)
        mixed=save('operations','一零一正.xlsx')
        self.shot('04-同时保存只预览山东',self.win)
        assert list(center.allocation_pending)==[('oid','山东仓')]
        stage,heads=mixed.layout_bridge.saved_handoff
        assert stage=='jst' and [h['warehouse'] for h in heads]==['山东仓']
        assert '河北仓' not in self.report['simulated_reads'][reads:]
        self.log('新一轮预览',requested=self.report['simulated_reads'][reads:],heads=[h['number'] for h in heads])
        assert self.report['simulated_reads'][reads:]==['山东仓']
        with closing(sqlite3.connect(self.path)) as db:
            versions=db.execute("SELECT warehouse,version FROM lifecycle_versions WHERE stage='operations' ORDER BY warehouse,version").fetchall()
            assert versions==[('山东仓',1),('山东仓',2),('河北仓',1),('河北仓',2)]
        self.log('每仓两版',versions=versions)

    def following_day(self):
        import result_semantics as sem
        win=self.win
        win.show_section(1)
        win.navigate(0)
        win.sales.add_paths([str(self.root/'本日.xlsx')])
        win.auto_check.stop()
        if not win.worker:
            win.start_load()
        self.until(lambda:win.worker is None and win.loaded,'检查当日补货建议')
        self.log('准备数据',today=self.spec['day'],previous=self.spec.get('previous_allocation'),inputs=self.spec['inputs'])
        self.shot('01-本日数据')
        win.navigate(1)
        win.store_widgets['T']['mode'].setCurrentIndex(1)
        self.tick()
        self.click(win.calculate_btn)
        self.until(lambda:win.worker is None and win.results.get('T'),'计算本轮建议')
        win.navigate(3)
        win.refresh_tables()
        rows=win.results['T']['rows']
        assert len(rows)==1
        r=rows[0]
        facts={k:r.get(k) for k in ('E','I','J','K','L','AU','AS','BI','AI','BV','_daily_policy')}
        qty=sem.order_quantity(r)
        self.log('本轮建议',qty=qty,facts=facts,state=win.states['T']['state'])
        self.shot('02-本轮计算')
        assert str(r['E'])=='0001' and r['AU']=='河北仓' and win.states['T']['state']=='已完成'
        assert [int(r[k]) for k in ('K','L')]==self.spec['inputs'][8:10]
        if '_policy_' in self.case:
            targets=r['_daily_policy']['targets']
            effective=win.results['T']['effective_settings']['daily_policies']
            issues=win.results['T']['daily_policy']['issues']
            by_kind={row['kind']:row for row in effective}
            self.log('上轮实配和待核',active=effective,issues=issues)
            assert len(effective)==2 and int(by_kind['increment']['used'])==self.spec['previous_allocation']
            if self.case.endswith('zero'):
                assert qty==100 and not by_kind['holding']['pending'] and not issues
                assert sorted(int(t['goal']) for t in targets)==[94,100]
            else:
                assert qty==40 and by_kind['holding']['pending']
                assert [(t['kind'],t['goal']) for t in targets]==[('increment',40)]
                assert len(issues)==1 and '与现货或在途是否重合待核' in issues[0]['reason']
        else:
            # Fixed sales, current on-hand and in-transit input define these controls.
            assert qty=={'self':17,'sales':68,'transit':45}[self.case.split('_')[-1]]

    def run(self):
        try:
            self.win.resize(1410,910)
            self.log('打开工作台')
            cases = {'mixed_zero':self.mixed_zero,
                     'two_windows':self.two_windows,
                     'return_evidence':self.return_evidence,
                     'save_before':self.save_window,'save_after':self.save_window,
                     'save_subset':self.save_window,'read_subset':self.save_window,
                     'purchase_scope':self.purchase_scope, 'scheduled_yield':self.scheduled_yield,
                     'publish':self.file_recovery,'edited_file':self.file_recovery,'census':self.census, 'actions':self.actions, 'parallel':self.parallel, 'stock':self.stock, 'restored':self.stock, 'auto_fetch':self.stock,
                     'missing':self.missing, 'stale':self.stale, 'redo':self.redo, 'scope':self.scope}
            if self.case in ('dual_direct','dual_takeover','dual_retry','dual_busy','dual_unknown','dual_strategy'):
                from allocation_handoff_smoke import exercise
                exercise(self)
            elif self.spec.get('allocation_shadow'):
                from operating_acceptance import shadow_preview
                shadow_preview(self)
            elif self.case in ["fresh_self","after_self","fresh_sales","after_sales","fresh_transit","after_transit","after_policy_zero","after_policy_partial"]:
                self.following_day()
            else:
                cases[self.case]()
            self.report['passed']=True
        except Exception:
            self.report['error']=traceback.format_exc()
            self.shot('失败现场', self.app.activeModalWidget() or self.app.activeWindow() or self.win)
        finally:
            self.save()
            self.win.job_dirty=False
            self.win._discard_close=True
            if self.case=='parallel' and self.report['passed']:
                # Leave the event loop running for the normal close guards and
                # deferred child destruction. A forced exit is not a valid pass.
                QTimer.singleShot(0,self.win,self.win.close)
            else:
                self.app.exit(0 if self.report['passed'] else 1)


def start_smoke(app, win, args):
    session = Session(app,win,Path(args[0]))
    for task in (win.jst_generator,win.aoxiang_workflows,win.browser_status,win.scheduled,win.jst_fulfillment_runner):
        task.timer.stop()
    win.jst_generator.stopped=True
    win.aoxiang_workflows.stopping=True
    win.browser_status.paused=True
    win.browser_status.initial.stop()
    import catalog_sync_ui
    catalog_sync_ui.collect_scoped=session.offline
    if session.case=='dual_visual':
        from allocation_handoff_smoke import install_visual_fixture
        install_visual_fixture(session)
        return
    QTimer.singleShot(550,win,session.run)
