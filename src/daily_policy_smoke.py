"""Windows Qt acceptance under the new-product test's isolated-root guards."""
from unittest.mock import patch
from PySide6.QtWidgets import QMessageBox
from PySide6.QtCore import QDateTime
from new_product_sources import STATIC,DYNAMIC
from daily_policy import contribution,dec
import special_plans as sp
import result_semantics as sem
import policy_progress as pp

SD,HB='山东仓','河北仓'


def check_quantity_notes(win, click, shot, check, write):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    def select(table,index):
        table.scrollTo(index)
        QApplication.processEvents()
        QTest.mouseClick(table.viewport(),Qt.MouseButton.LeftButton,pos=table.visualRect(index).center())
    click(win.nav[3])
    select(win.overview,win.overview.model().index(win.overview_codes.index('NS03'),0))
    win.mode.setCurrentText('全部商品')
    shown={}
    for sku,q,daily in [('SOLD',24,18),('DAY46',6,0),('DAY45',30,30)]:
        idx=next(i for i,row in enumerate(win.model.rows) if row['E']==sku)
        select(win.table,win.proxy.mapFromSource(win.model.index(idx,1)))
        splitter=win.detail_panel.parentWidget()
        splitter.setSizes([splitter.width()//2,splitter.width()//2])
        QApplication.processEvents()
        shown[sku]=win.details.toPlainText().split('常规资格判定')[0]
        check(all(part in shown[sku] for part in (f'本轮安排 {q} 件',f'日常基准 {daily}',f'政策净增 {q-daily}'))
              and '实际补货' not in shown[sku],sku+' 商品详情的日常基准、政策增量及本轮安排')
        win.details.verticalScrollBar().setValue(0)
        shot(win.detail_panel,'数量说明-'+sku)
    write('商品数量说明.json',shown)


def exercise(win,modal,report,evidence,click,wait,drop,shot,check,button,
             modes,import_file,run_calculation,capture,write):
    from special_ui import Desk
    from policy_editor_ui import PolicyEditor,ImportReview
    from PySide6.QtWidgets import QFileDialog
    from warehouse_execution import heads
    from openpyxl import load_workbook
    import order_identity
    import export_locations
    path=win.work_repository.path
    win.jst_generator.stopped=True
    win.aoxiang_workflows.stopping=True
    win.browser_status.paused=True
    win.browser_status.initial.stop()
    for task in (win.jst_generator,win.aoxiang_workflows,win.browser_status,win.scheduled,win.jst_fulfillment_runner):task.timer.stop()
    if report['phase']=='policy-home':
        from policy_overview_smoke import exercise as home
        home(win,evidence,click,shot,check,button,write)
        return
    if report['phase']=='policy-templates':
        from policy_template_smoke import exercise as templates
        templates(win,modal,evidence,click,shot,check,button)
        return
    marker=['计算']
    def handle(d):
        title=d.windowTitle()
        if isinstance(d,PolicyEditor):
            if d.property('checkingPolicy'):return False
            d.setProperty('checkingPolicy',True)
            name,mode,store,sku,n,wh,extra=spec
            d.name.setText(name)
            d.start.setDateTime(QDateTime.currentDateTime().addDays(-1))
            goal='额外新增' if extra else '新增数量' if mode=='固定新增' else mode
            check(d.pages.count()==4 and not hasattr(d,'quota'),'逐店计划无整单配额 '+name)
            if name=='持有下限18':
                target=evidence/(name+'导入.xlsx')
                with patch.object(QFileDialog,'getSaveFileName',return_value=(str(target),'Excel (*.xlsx)')):
                    click(button(d,'下载门店明细模板'))
                book=load_workbook(target)
                book.active.append([store,sku,goal,n,None])
                book.active['F1']='库存单位'
                book.active['F2']='箱'
                book.save(target);book.close()
                with patch.object(QFileDialog,'getOpenFileName',return_value=(str(target),'')):
                    click(button(d,'导入门店执行明细'))
                check(d.details[(store,sku)]['target']==str(n),
                      '按 SKU 原量导入 '+name)
                click(d.forward)
            else:
                from policy_plan_smoke import product
                product(d,sku,goal,n)
                shot(d,name)
                click(d.forward)
                d.store_picker.select([store,'NS01'] if name=='增量目标24' else [store])
            click(d.forward)
            if name=='增量目标24':
                d.grid.selectRow(1)
                d.bulk_type.setCurrentText('持有下限')
                d.bulk_qty.setText('6')
                click(button(d,'应用到高亮行'))
                check(d.grid.model().rows[1][3:5]==['持有下限','6'],'同款第二家店单独改持有量')
            click(d.forward)
            if d.pages.currentIndex()!=3:raise ValueError(d.error.text())
            shot(d,name+'发布')
            click(d.forward)
            if not d.value:raise ValueError(d.error.text())
            check(d.value['lines'][0]['auto_warehouse'],'按店发布，按日常实际仓执行 '+name)
        elif isinstance(d,ImportReview):
            shot(d,'政策明细'+spec[0])
            click(button(d,'加入所选行'))
        elif title in ('本轮政策核对','日常政策进度'):
            shot(d,title+marker[0]);d.reject()
        elif title=='确认本次库存分配':
            shot(d,title+marker[0]);click(button(d,'确认生成'))
        elif title=='签发与导出结果':
            shot(d,'签发与导出结果');click(button(d,'继续本次补货'))
        elif d.objectName()=='deliveryConfirm':
            click(button(d,'确认签发并导出'))
        elif d.objectName()=='merchantSelection':
            d.destination.setText(str(evidence/'签发'))
            d.select_all(True);shot(d,'签发勾选');d.accept()
        elif d.objectName()=='lifecycleReview':
            d.complete.setChecked(True);d.extra_ack.setChecked(True);shot(d,'运营差异'+marker[0]);click(d.save)
        elif isinstance(d,QMessageBox):
            if d.button(QMessageBox.StandardButton.Yes) and title in ('确认启用执行','导出已签发版本','确认生成聚水潭订单'):
                click(d.button(QMessageBox.StandardButton.Yes))
            elif d.icon()==QMessageBox.Icon.Information:d.accept()
            else:raise ValueError(title+' '+d.text()+' '+d.detailedText())
        else:return False
        return True
    modal['handler']=handle
    if report['phase']=='policy-po':
        import json
        from datetime import date,timedelta
        from policy_round import FIELDS
        expected=json.loads((evidence.parent/'expected.json').read_text('utf8'))
        desk=Desk(win,'policy')
        desk.show()
        i=desk.plans.findText('增量目标24 · V1')
        check(i>=0,'读取已有政策')
        desk.plans.setCurrentIndex(i)
        desk.tabs.setCurrentIndex(0)
        click(button(desk,'刷新工作台'))
        shot(desk,'目标与差额')
        check(expected['summary'] in desk.round_note.text(),desk.round_note.text())
        actual={}
        for i in range(desk.rows.rowCount()):
            row={key:desk.rows.item(i,j).text() for j,(key,_) in enumerate(FIELDS)}
            actual[row['store']]=row
        check(set(actual)==set(expected['rows']),'逐店明细完整')
        for store,fields in expected['rows'].items():
            for key,value in fields.items():
                check(actual[store][key]==value,f'{store} {key} 预期 {value} 实测 {actual[store][key]}')
        with sp.connection(path) as db:
            next_day=(date.fromisoformat(win.job_day)+timedelta(days=1)).isoformat()
            used=next(r for r in pp.freeze(db,['NS03'],next_day)['NS03'] if r['title']=='增量目标24')
            check(bool(used['hold']) if expected['used'] is None else dec(used['used'])==expected['used'],
                  '下一业务日新增目标扣减 '+str(used['used'])+' '+used['hold'])
        write('逐店进度.json',actual)
        click(desk.preview_button)
        desk.reject()
        return
    if report['phase']=='policy-resume':
        from datetime import date, timedelta
        import json
        previous=json.loads((evidence/'重做分配覆盖.json').read_text('utf8'))
        with sp.connection(path) as db:
            current=[[store,h['warehouse'],sku,a['title'],status,str(q),str(used)]
                     for store in ('NS02','NS03') for h,sku,a,status,q,used,_ in pp.history(db,store)]
            check(previous==current,'重启后六条政策的有效覆盖与重做后完全一致')
            following=pp.freeze(db,['NS03'],(date.fromisoformat(win.job_day)+timedelta(days=1)).isoformat())['NS03']
            used={a['title']:a for a in following}
            check(dec(used['增量目标24']['used'])==6 and dec(used['日常外加6']['used'])==6
                  and used['持有下限18']['pending'],'下一业务日预读，增量按最新实配只扣一次，在办与在途待核')
            write('下一业务日只读试算.json',following)
        desk=Desk(win,'policy');desk.reload(used['增量目标24']['plan']);desk.show()
        desk.tabs.setCurrentIndex(0)
        marker[0]='重启';click(desk.preview_button);desk.reject()
        return
    click(win.top_nav[1]);click(win.nav[0])
    import_file(win.focus_import_btn,'运营清单V1.xlsx',lambda:win.offered_focus and win.offered_focus['name']=='运营清单V1')
    modes(STATIC,DYNAMIC)
    drop(win.sales,'三店补货建议.xlsx')
    wait(lambda:win.loaded and win.worker is None,'检查输入')
    win.store_widgets['NS02']['mode'].setCurrentIndex(2)
    win.store_widgets['NS02']['amount'].setText('156.00')
    run_calculation();before=capture('日常基准')
    desk=Desk(win,'policy');desk.show()
    desk.actor.setText('隔离验收')
    specs=[('增量目标24','固定新增','NS03','SAME',24,SD,False),
           ('持有下限18','持有下限','NS03','SAME',18,SD,False),
           ('日常覆盖24','固定新增','NS03','DAY45',24,HB,False),
           ('日常外加6','固定新增','NS03','SOLD',6,HB,True),
           ('零日常补6','固定新增','NS03','DAY46',6,HB,False),
           ('预算不足','固定新增','NS02','DAY45',48,HB,False)]
    ids={}
    for spec in specs:
        click(button(desk,'新建'+sp.KINDS['policy']))
        if modal['error']:raise ValueError(modal['error'])
        ids[spec[0]]=desk.key()
    if not desk.on.isChecked():desk.on.click()
    check(desk.on.isChecked() and not desk.claim_button.isEnabled(),'启用六项政策，独立分配入口已关闭')
    shot(desk,'政策工作台');desk.hide()
    run_calculation();after=capture('合单')
    a=next(r for r in win.results['NS01']['rows'] if r['E']=='SAME')['_daily_policy']['targets'][0]
    check(a['kind']=='holding' and a['maintain'] and dec(a['chosen'])==6,'同款第一店按持有下限6，双仓店按新增24')
    write('政策依据.json',{s:dict(rows={d['E']:d.get('_daily_policy') for d in win.results[s]['rows']},
                              state=win.results[s].get('daily_policy')) for s in before})
    for store in before:
        for sku,r in before[store]['rows'].items():
            expected=({'SAME':24,'SOLD':24,'DAY46':6}.get(sku,r['quantity']) if store=='NS03' else r['quantity'])
            actual=after[store]['rows'][sku]['quantity']
            check(actual==expected,f'{store} {sku} 预计{expected} 实际{actual}')
    check(win.results['NS02']['budget']['spent']==156,'河北日常用满156元，政策未挤占')
    if report['phase']=='policy-paired':
        click(win.nav[3])
        modal['menu_click']('选择','勾选当前可签发结果')
        click(win.daily_desk.review.sign)
        wait(lambda:win.worker is None and win.signing_footer.import_returns.isVisible(),'正常签发并导出合单')
        with sp.connection(path) as db:
            check(len(heads(db))==4 and db.execute('SELECT count(*) FROM special_runs').fetchone()[0]==0,
                  '三店四仓单，无独立政策执行单')
        shot(win,'签发完成')
        verify_comments(list((evidence/'签发').glob('*.xlsx')),check)
        return
    check_quantity_notes(win,click,shot,check,write)
    click(win.nav[3]);click(win.policy_review_btn);click(win.issue_btn)
    with sp.connection(path) as db:
        orders=sorted(heads(db),key=lambda h:(h['store']!='NS03',h['warehouse'],h['store']))
        check(len(orders)==4 and db.execute('SELECT count(*) FROM special_runs').fetchone()[0]==0,'三店四仓单，无独立政策执行单')
    folder=evidence/'签发';folder.mkdir()
    with patch.object(export_locations,'directory',return_value=str(folder)):
        click(win.merchant_btn);wait(lambda:win.worker is None,'导出')
    def digests():
        values={}
        for p in folder.rglob('*.xlsx'):
            book=load_workbook(p,read_only=True)
            try:values[str(p)]=[(s.title,list(s.values)) for s in book]
            finally:book.close()
        return values
    first=digests()
    click(win.merchant_btn);wait(lambda:win.worker is None,'复用原导出')
    check(digests()==first,'重复导出四单的全部业务单元格和隐藏页签发标识一致')
    files=list(folder.glob('*.xlsx'))
    verify_comments(files,check)
    downstream(win,orders,files,evidence,modal,click,wait,shot,check,button,write,marker)
    desk.reload(ids['增量目标24']);desk.show();click(desk.preview_button);desk.reject()


def verify_comments(files,check):
    from openpyxl import load_workbook
    import order_identity
    check(len(files)==4,'导出四张原仓单')
    for f in files:
        b=load_workbook(f)
        seen=set()
        for s in b:
            if s.title==order_identity.SHEET:continue
            for row in list(s.rows)[1:]:
                sku=row[4].value
                if not sku:continue
                if sku in seen:raise AssertionError('重复行 '+sku)
                seen.add(sku)
                if s.title=='政策单':
                    cell=row[16]
                    check(cell.comment and cell.comment.text.startswith(f'签发数量 {cell.value} 件 ·')
                          and '实际补货' not in cell.comment.text,sku+' 签发批注与 Q 列一致')
        b.close()


def downstream(win,orders,files,evidence,modal,click,wait,shot,check,button,write,marker):
    import catalog_sync_ui,warehouse_catalog as wc
    import jst_order_store as jst
    from openpyxl import load_workbook
    from lifecycle_batch_ui import BatchImport
    from lifecycle_home_ui import LifecycleWidget
    from jst_ui import GenerationDialog
    from PySide6.QtWidgets import QDialog,QVBoxLayout
    path=win.work_repository.path
    calls=[]
    def collect(owner,folder,path,warehouses,*args,**kwargs):
        wh,=warehouses
        calls.append(wh)
        repo=wc.Repository(folder)
        data=repo.catalogs()[wh]
        if wh==SD:
            f=evidence/('隔离仓库存'+str(len(calls))+'.xlsx')
            b=load_workbook(data['source_path'])
            assert b.active['A2'].value=='SAME' and b.active['F1'].value=='可用数'
            b.active['F2']=30
            b.save(f);b.close()
            data=wc.import_catalog(str(f),wh)
        repo.save(data)
        receipt={k:data[k] for k in ('warehouse','revision','source_sha256')}
        receipt.update(purpose='default_catalog',apply_id='隔离'+str(len(calls)))
        return dict(stopped=False,batch=dict(purpose='default_catalog',items=[
            dict(account=dict(warehouse=wh),adoption=receipt)]))
    def observe(stage):
        with sp.connection(path) as db:
            events=[]
            for store in ('NS02','NS03'):
                for h,sku,a,status,q,used,info in pp.history(db,store):
                    events.append([store,h['warehouse'],sku,a['title'],status,str(q),str(used)])
            write(marker[0]+stage+'覆盖.json',events)
            expected={'签发':24,'回传':24,'运营':24,'分配':18}[stage] if marker[0]!='重做' else 6
            current=[x for x in events if x[2]=='SAME']
            check(len(current)==2 and all(x[4]==('实配' if stage=='分配' else stage) and
                  dec(x[5])==expected for x in current),'两政策进度 '+marker[0]+stage+' '+str(current))
            return events
    def process(selected,paths):
        d=BatchImport(win,win,'return',selected);d.show();d.add_paths(list(map(str,paths)))
        check(d.read_ready and len(d.documents)==len(selected),'门店回传整单识别 '+marker[0])
        d.preview()
        check(d.review is not None and len(d.plan['plans'])==len(selected),'确认单预览 '+marker[0])
        d.review.complete.setChecked(True);d.review.extra_ack.setChecked(True)
        shot(d.review,'回传'+marker[0]);click(d.review.save)
        check(d.receipt is not None and all(x['changed'] for x in d.receipt),'门店回传已保存 '+marker[0])
        observe('回传')
        pane=QDialog(win);pane.resize(1360,820)
        panel=LifecycleWidget(win,'operations',selected,parent=pane)
        QVBoxLayout(pane).addWidget(panel);pane.show();panel.query()
        try:
            wait(lambda:panel.records and panel.table.isEnabled(),'运营签发读取')
            click(button(panel,'勾选本页'));check(len(panel.checked)==len(selected),'运营勾选 '+marker[0])
            shot(panel,'运营签发'+marker[0]);click(button(panel,'采用回传并运营签发'))
        finally:panel.shutdown();pane.reject()
        observe('运营')
        with patch.object(catalog_sync_ui,'collect_scoped',side_effect=collect):
            g=GenerationDialog(win,win,selected,fresh=True)
            g.show();g.order_mode.setCurrentIndex(1)
            click(g.preview_btn)
            check(g.plan is not None and len(g.plan['payload']['plans'])==len(selected),
                  '分配预览 '+marker[0]+' '+g.summary.text()+' '+g.status.text())
            shot(g,'预览分配'+marker[0]);click(g.generate_btn)
            wait(lambda:g.worker is None,'确认生成')
            check(g.receipt and len(g.receipt['generated'])==len(selected),'已生成 '+marker[0]+' '+g.status.text())
            shot(g,'已分配'+marker[0])
            import export_locations
            destination=evidence/(marker[0]+'本地聚水潭单')
            destination.mkdir()
            with patch.object(export_locations,'initial_directory',return_value=str(destination)):
                click(g.select_completed_btn);click(g.export_saved_btn)
                wait(lambda:g.export_worker is None and not g.export_queue,'导出本地聚水潭单')
                check(len(list(destination.rglob('*.xlsx')))==len(selected),'每张仓单一份聚水潭文件 '+marker[0])
            shot(g,'本地导出'+marker[0]);g.reject()
        observe('分配')
        with sp.connection(path) as db:
            saved={}
            for h in orders:
                gid=jst.active(db,h)
                plan=jst.decode(db.execute('SELECT payload,digest FROM jst_generations WHERE gid=?',(gid,)).fetchone())
                saved[h['store']+h['warehouse']]={k:plan[k] for k in ('head','gid','rows','summary')}
            write(marker[0]+'分配.json',saved)
            return saved
    def sku(data,key,code):return next(r for r in data[key]['rows'] if r['sku']==code)
    observe('签发')
    marker[0]='首轮'
    first=process(orders,files)
    a,b='NS03'+SD,'NS01'+SD
    check(dec(sku(first,a,'SAME')['quantity'])==18 and dec(sku(first,b,'SAME')['quantity'])==12,
          '山东30件，先分NS03后分NS01，各店日常12件，NS03实配18件')
    second_file=evidence/'改量回传.xlsx'
    book=load_workbook(next(f for f in files if 'NS03' in f.name and SD in f.name))
    s=book['政策单'];check(s['E2'].value=='SAME','回传原政策行');s['Q2']=6
    book.save(second_file);book.close()
    marker[0]='重做'
    after=process([h for h in orders if h['store']+h['warehouse']==a],[second_file])
    check(dec(sku(after,a,'SAME')['quantity'])==6 and dec(sku(after,a,'SAME')['policy_gain'])==0,'回传改6件重算，政策增量归零')
    check(all(after[k]==first[k] for k in first if k!=a),'另外三张仓单编号、数量、金额、状态不变')
    check(calls.count(SD)==2 and calls.count(HB)==1,'首轮两仓各查一次，重做仅查山东一次')
    write('库存查询.json',calls)
